"""PaperHandler — read scientific papers from the v2 store.

Bodies are read-only via ``get`` / ``search``; ingest happens
out-of-band via :func:`precis.ingest.add.precis_add`, ``precis add FILE.pdf``,
or ``precis watch`` with a PDF in ``inbox/papers/``. ``put`` requests paper
stubs or queues supplementary-information acquisition with ``mode='fetch-si'``;
it never writes a body. ``edit`` is scoped to *bibliographic metadata*
(authors / year / title / abstract / doi / arxiv / journal / entry_type)
plus the ``args=`` lifecycle doors — ``retire`` / ``redirect_to`` /
``merge_into``, the wrong-body repair set (``drop_body`` /
``move_body_to`` / ``split_body`` / ``clear_abstract``, gr514995) and
the single-row identifier removal (``drop_identifier``, gr513878); it
never edits block text in place. The one ``put`` door that writes a
chunk is the append-only note timeline (gr521094):
``put(kind='paper', id=<paper>, text='...')`` appends a ``paper_note``
chunk — notes live in their own ``ord < 0`` band (migration 0262) so no
body predicate, body rewrite or re-ingest touches them; the overview
shows the newest, ``view='comments'`` lists them all,
``delete(id=.., args={'comment': K})`` hides one — never an in-place
edit.

Stub puts accept caller-supplied authors through the existing byline writer.
They seed the cite key and populate ``paper_authors`` on a fresh mint; a
deduplication hit keeps its byline and names the explicit metadata-edit call.
S2 verification also persists its byline and journal on fresh stubs: the
stub upsert uses authors for cite keys without writing the byline itself.

DOI status reads use the fetch-status table before acquisition handling.
An unheld DOI reports unresolved there, while an ordinary DOI get can
request acquisition.

Superseded paper restoration is CLI-only (``precis garden restore``);
MCP/web handlers expose no restore-superseded write door.
Superseded-handle resolution on link/edit/put/tag emits a per-call footer
receipt through the shared hint bus, exempt from advice cooldown/caps because
it names the ref actually changed. Reads keep a cooled-down merge note in the
footer. Delete refuses superseded handles before normalization and names the
survivor's explicit delete call, so a stale address cannot retire its survivor.

Slug parsing supports the canonical slug-with-chunk syntax used across
v2:

    wang2020state              — overview
    wang2020state~38           — block at pos=38
    wang2020state~38..42       — block range pos∈[38,42]
    wang2020state/cite/bib     — view shortcut path
    wang2020state/abstract     — view shortcut path
    wang2020state/toc          — view shortcut path
    wang2020state~38..42/toc   — TOC scoped to a range (drill-down, phase 3.5)
    wang2020state~38/sentences — the chunk's sentences numbered s0, s1, …
    wang2020state~38/sentences/s40..80 — resumable span window (budget cut)
"""

from __future__ import annotations

import contextlib
import dataclasses
import difflib
import json
import logging
import re
import shlex
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple

import psycopg

from precis import settings
from precis._result_budget import body_bytes
from precis._result_budget import size_cell as _size_cell
from precis.dispatch import Hub, InitError
from precis.errors import (
    BadInput,
    Denied,
    Gone,
    NotFound,
    PrecisError,
    ResultBudgetExceeded,
    Unsupported,
    Upstream,
)
from precis.format import render_agent_table
from precis.handlers import _comment_timeline as tl
from precis.handlers._exclude_closure import resolve_exclude_paper_ids
from precis.handlers._eye import is_eye_view
from precis.handlers._paper_format import (
    ENTRY_TYPE_VOCAB,
    _clean_inline_text,
    _format_authors,
    _render_citation,
    _strip_jats,
)
from precis.handlers._paper_search import (
    _BROAD_LEG_CAP,
    BylineSearch,
    FusedBlockSearch,
    PaperSearchResultRenderer,
    _coerce_search_year,
    _dedup_card_hits,
    refuse_diagnostic_queries,
)
from precis.handlers._paper_text import (
    _is_caption_only_block,
    _is_image_only_block,
    _looks_like_caption,
    _page_spans,
    _render_block_body,
)
from precis.handlers._serves_scope import serves_quest_id, serving_ref_ids
from precis.handlers._slug_ref_shared import (
    reject_chunk_or_path_view,
    resolve_live_slug_ref,
)
from precis.ingest.cards import GENERATED_LABEL, rewrite_cards
from precis.ingest.text_chunker import CHUNKER_VERSION as _PAPER_CHUNKER_VERSION
from precis.mcpd.verbcall import render_verb
from precis.protocol import ArgsSpec, Handler, KindSpec
from precis.response import Response, ResponseImage
from precis.store import (
    SEMANTIC_DISTANCE_FLOOR,
    Ref,
    Store,
    Tag,
)
from precis.store._body_predicate import has_body_sql
from precis.store._chunks_ops import _year_range_clauses
from precis.store._corrections_ops import TIERS, ChunkCorrection, correction_matches
from precis.store._identifiers_ops import (
    _DOI_RE,
    _normalise_identifier,
    detect_identifier_scheme,
)
from precis.store._review_ops import trust_refusal
from precis.store._stub_predicate import ACQUIRE_RESTAMP_MIN_HOURS
from precis.store._tag_filter import build_tag_filter, tag_filter_echo
from precis.store._venue_ops import ISSN_NORMALISE_SQL, VenueMetrics
from precis.store.types import ONE_PAGE_COVERAGE_NOTE, ChunkRow
from precis.utils import handle_registry, record_frame
from precis.utils.authors import (
    author_display,
    author_links,
    entry_from_author_row,
    normalize_authors,
    paper_scholar_link,
)
from precis.utils.authors import author_names as _shared_author_names
from precis.utils.block_selector import (
    _RANGE_RE,  # noqa: F401 — re-exported for tests
    parse_block_selector,
)
from precis.utils.edit_resolve import normalize_dry_run
from precis.utils.embed_query import embed_query
from precis.utils.glyph_health import (
    glyph_caveat,
    glyph_suspected,
    passage_glyph_caveat,
)
from precis.utils.link_tag_ops import (
    apply_link_ops,
    apply_tag_ops,
    format_link_tag_ack,
    merge_link_reason,
    require_link_target,
    require_tag_ops,
    validate_link_mode,
)
from precis.utils.match_all import fold_match_all_q
from precis.utils.next_block import render_next_section
from precis.utils.record_cite import RECORD_TYPES, is_record_cite, record_type_of
from precis.utils.search_merge import (
    SearchHit,
    block_hits_to_search_hits,
    distance_as_similarity,
    scores_are_distances,
)
from precis.utils.secret_scan import mask_secrets
from precis.utils.text import excerpt as _excerpt
from precis.utils.title_merge import (
    _MIN_IDENTICAL_TITLE_TOKENS,
    _first_family,
    _title_identity_key,
    content_tokens,
    title_merge_refusal,
)
from precis.utils.title_views import title_md, title_plain
from precis.utils.toc import ChunksForToc
from precis.utils.toc_db import render_from_store

if TYPE_CHECKING:
    from precis.store._dependants import DependantsPage

log = logging.getLogger(__name__)


def _pa(ref: Ref) -> str:
    """Universal document-record handle (e.g. ``pa123`` / ``cf123``).

    Reads the code from ``ref.kind`` so the handle follows the ref's
    actual kind — paper refs render ``pa<id>``, cfp refs render
    ``cf<id>`` — letting :class:`CfpHandler` reuse the paper rendering
    path verbatim without minting cross-kind handles."""
    return handle_registry.format_handle(ref.kind, ref.id)


def _first_blocks_step(ref: Ref, n_blocks: int) -> tuple[str, str] | None:
    """The Next-block row for "read the body" — ``~0..5`` when body
    chunks exist, else the fetch-state read a body-less ref needs.

    Advertising ``~0..5`` on a ref with no body chunks teaches a call
    that deterministically ``NotFound``s; agents kept executing it and
    re-probing (gr817805 — four sessions hit the same range on stubs).
    ``view='status'`` names the stub/card-only state and the last fetch
    outcome. That view is paper-only — other kinds sharing this handler
    drop the row rather than name a call their view enum refuses."""
    if n_blocks:
        return (
            f"{render_verb('get', None, id=_pa(ref) + '~0..5')}",
            "read the first 6 chunks",
        )
    if ref.kind == "paper":
        return (
            f"{render_verb('get', None, id=str(_pa(ref)), view='status')}",
            "check the fetch state — no body chunks yet",
        )
    return None


def _blocks_range_not_found(store: Store, ref: Ref, lo: int, hi: int) -> NotFound:
    """``NotFound`` for a ``~LO..HI`` block read past the last block:
    name the paper's block count and its valid range so a probing
    caller stops instead of stepping further out (gr547805 — a probe
    walked ~70..79, ~80..89, ~90..99 on a shorter paper)."""
    total = store.chunks.count_chunks(ref.id)
    if not total:
        # A stub/card-only ref: ``view='toc'`` renders only "no chunks
        # yet" — a dead end the gr817805 callers re-probed ``~0..5``
        # off. ``view='status'`` names the body state and the last
        # fetch outcome; it is a paper-only view, other kinds keep the
        # TOC pointer alone.
        steps = []
        if ref.kind == "paper":
            steps.append(f"{render_verb('get', None, id=str(_pa(ref)), view='status')}")
        steps.append(f"{render_verb('get', None, id=str(_pa(ref)), view='toc')}")
        return NotFound(
            f"no blocks in {ref.slug} for range ~{lo}..{hi} — "
            f"{ref.slug} has no body blocks",
            next=steps,
        )
    return NotFound(
        f"no blocks in {ref.slug} for range ~{lo}..{hi} — "
        f"{ref.slug} has {total} blocks, valid: ~0..{total - 1}",
        next=[
            f"{render_verb('get', None, id=f'{_pa(ref)}~{max(0, total - 10)}..{total - 1}')}",
            f"{render_verb('get', None, id=str(_pa(ref)), view='toc')}",
        ],
    )


def _retired_note(report: Any) -> str:
    """The body-ops ack suffix naming retired chunks the delete also
    took (``BodyReport.retired_chunks``); empty when there were none."""
    n = getattr(report, "retired_chunks", 0)
    return f" (+{n} retired)" if n else ""


def _links_removed_note(report: Any) -> str:
    """The body-ops ack suffix naming chunk-anchored links the delete's
    cascade took (``BodyReport.chunk_links_removed``) — links anchored
    on retired donor chunks have no copy to re-point onto."""
    n = getattr(report, "chunk_links_removed", 0)
    return f", {n} retired-chunk link(s) removed" if n else ""


def _dropped_content_ids(identifiers: list[str], kept_pdf: str | None) -> list[str]:
    """The content ids a drop actually removes — under ``keep_pdf`` only
    ``content_hash`` and the non-kept ``pdf_sha256`` rows go; the kept
    sha's row and ``paper_id``/``pub_id`` stay (gr513878)."""
    if kept_pdf is None:
        return list(identifiers)
    return [
        i
        for i in identifiers
        if i.startswith("content_hash:")
        or (i.startswith("pdf_sha256:") and i != f"pdf_sha256:{kept_pdf}")
    ]


def _junk_exclude(tags: list[str] | None) -> list[str] | None:
    """``['JUNK:junk']`` unless the caller pinned a ``JUNK:`` tag.

    The default exclusion for the paper read paths (gr520915): a
    ``JUNK:junk`` ref verdict drops the paper out of search, browse and
    count views. An explicit ``JUNK:`` filter — ``tags=['JUNK:junk']``
    for the audit view, ``tags=['JUNK:substantive']`` — means the caller
    is deliberately working the axis, so the default stays off. The
    prefix check is case-sensitive like ``parse_strict``: a lowercase
    ``junk:x`` is an open tag, not the axis. Raw or normalized tags both
    work — a closed-axis pin is already uppercase in the input.
    """
    if any(t.strip().partition(":")[0] == "JUNK" for t in tags or ()):
        return None
    return ["JUNK:junk"]


def _iso_z(dt: datetime) -> str:
    """An ISO timestamp for a ``next:`` continuation arg or a scope label.

    UTC under the ``Z`` label — an offset-aware bound (``+02:00``)
    printed naive-style would claim the wrong hour — and fractional
    seconds kept, so a sub-second landing stamp doesn't round onto a
    boundary the next window re-reads.
    """
    utc = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    base = utc.strftime("%Y-%m-%dT%H:%M:%S")
    return f"{base}.{utc.microsecond:06d}Z" if utc.microsecond else f"{base}Z"


def _promote_first_query_leg(
    q: str | None, queries: list[str] | None
) -> tuple[str | None, list[str] | None]:
    """A bare ``queries=`` promotes its first usable phrasing to ``q``.

    ``q`` is leg 0 of the fused broad set either way (gr799613):
    ``queries=['a', 'b']`` with no ``q=`` is the same search as
    ``q='a', queries=['b']``. A blank entry can't carry a leg — the
    first *usable* phrasing takes the slot; a ``'*'`` entry is the
    match-all spelling, folded to no-query like a blank (gr538071), so
    it can't take the slot or ride as a leg either. An all-blank /
    all-``'*'`` list leaves ``q`` empty so the caller's door keeps its
    own refusal. Callers gate on ``kind == 'paper'`` — ``cfp``/
    ``datasheet`` share
    :meth:`PaperHandler.search` but keep their queryless ``queries=``
    refusals.
    """
    if (q is None or not q.strip()) and queries:
        legs = [
            s.strip()
            for s in queries
            if isinstance(s, str) and s.strip() and s.strip() != "*"
        ]
        if legs:
            return legs[0], legs[1:] or None
    return q, queries


@contextlib.contextmanager
def _body_op_tx(store: Store, door: str) -> Iterator[Any]:
    """``store.tx()`` with the body doors' DB-error mapping.

    ``deadlock_detected`` becomes ``Upstream`` with a retry hint — the
    op is atomic, so the victim rolls back cleanly and a retry is safe.
    A check violation becomes ``BadInput``: a ``trust:`` refusal
    (migration 0214's guards, on a link or ref the ``computed`` door
    can't restamp) carries the trigger's hint as ``next=`` via
    :func:`trust_refusal`; anything else is a constraint the caller
    tripped and gets a gripe-pointers ``next=``.

    ``SET LOCAL statement_timeout`` lifts the role's defensive bound
    for the door's statements (gr516498): the re-home is a handful of
    set-based statements, but the ``chunk_embeddings`` copy feeds one
    HNSW index insertion per chunk. A 5.7 k-chunk body cost ~6.5 s
    (~1 ms/chunk) on a quiet dev DB, but that understates prod badly —
    the reported 5,724-chunk split outran the 120 s ``agent_rw`` bound
    (deploy/roles/postgres), i.e. ≥21 ms/chunk. 600 s covers ~28
    k-chunk bodies at the prod rate while still bounding a genuinely
    wedged statement; a cancellation still maps to ``Upstream`` with a
    retry hint.
    """
    try:
        with store.tx() as conn:
            conn.execute("SET LOCAL statement_timeout = '600s'")
            yield conn
    except psycopg.errors.DeadlockDetected as exc:
        raise Upstream(
            f"{door} lost a lock deadlock — nothing was written",
            next="retry the edit; if deadlocks repeat, another session is "
            "holding a write on one of the refs — file a gripe naming them",
        ) from exc
    except psycopg.errors.QueryCanceled as exc:
        raise Upstream(
            f"{door} hit the statement timeout — nothing was written",
            next="retry the edit; if it times out again the body is too "
            "large for one transaction — file a gripe naming the refs",
        ) from exc
    except psycopg.errors.CheckViolation as exc:
        refusal = trust_refusal(exc)
        if refusal is not None:
            raise refusal from exc
        raise BadInput(
            f"{door} refused by a database check: {exc.diag.message_primary}",
            next=exc.diag.message_hint or "file a gripe naming the refs",
        ) from exc


#: The most live body chunks a door re-homes in one transaction
#: (gr516498): the lifted ``_body_op_tx`` bound (600 s) covers ~28 k
#: chunks at the worst observed prod rate — the 5,724-chunk split that
#: outran the 120 s ``agent_rw`` bound, i.e. ≥21 ms/chunk. 20 k keeps
#: ~30% headroom under that rate; past it the door refuses up front
#: rather than dying mid-transaction on the timeout.
_BODY_OP_MAX_CHUNKS = 20_000

#: Default ``page_size`` of a paper search by row shape: one row per paper
#: vs one row per matching chunk (``unique_per='chunk'``, ``scope=``,
#: ``mode='verbatim'``). Chunk rows are ~30 tokens each; the benchmark put
#: the first gold chunk at ranks 11-20 often enough to widen the page.
_PAPER_ROWS_PAGE_SIZE = 25
_CHUNK_ROWS_PAGE_SIZE = 20


def _refuse_oversized_body(probe: Any, door: str, handle: str) -> None:
    """Refuse a body door whose chunk count can't fit the lifted
    ``_body_op_tx`` bound — up front, with ``next=``, instead of a
    mid-transaction ``QueryCanceled`` (gr516498)."""
    if probe.chunks <= _BODY_OP_MAX_CHUNKS:
        return
    raise BadInput(
        f"{handle} holds {probe.chunks} body chunk(s) — over the "
        f"{_BODY_OP_MAX_CHUNKS}-chunk ceiling, {door} cannot finish "
        "inside one transaction's statement_timeout",
        next="a body this size needs a batched path the body doors do "
        "not have yet — file a gripe naming the ref",
    )


#: ``DREAM:`` values only system code mints on a paper — ``acquire``
#: (the stub stamp :meth:`PaperHandler.acquire` writes on a fresh
#: mint) and ``consolidated`` (a supersede merge's provenance).
#: ``speculative`` stays agent-writable.
_DREAM_SYSTEM_VALUES = frozenset({"consolidated", "acquire"})


def _refuse_system_dream(tags: list[str] | None, *, kind: str, verb: str) -> None:
    """Refuse author writes of the system-set ``DREAM:`` values —
    on either spelling (gr802627 review).

    The *resolved* closed namespace and value decide: the bare-flag
    canonicalisation (:meth:`Tag.parse_strict`) lands ``acquire`` as
    ``DREAM:acquire`` on this kind, so the bare flag and the explicit
    ``DREAM:acquire`` refuse alike — while an ``OPEN:``-sentinel
    spelling resolves to the stored open row it names and writes
    through. Mirrors ``MemoryHandler``'s write-boundary guard; the
    acquisition workflow stamps via ``store.add_tag`` directly, so
    the guard lives at the agent-facing doors, not in
    :func:`apply_tag_ops`."""
    for t in tags or []:
        if not isinstance(t, str):
            continue
        try:
            stored = str(Tag.parse_strict(t.strip(), kind=kind))
        except BadInput:
            stored = t.strip()
        prefix, sep, value = stored.partition(":")
        if sep and prefix == "DREAM" and value in _DREAM_SYSTEM_VALUES:
            raise BadInput(
                f"{verb}(kind={kind!r}) cannot write {t!r} — "
                f"DREAM:{value} is system-set provenance, "
                "not author-writable",
                next=(
                    "DREAM:acquire is stamped by the stub-mint itself — "
                    'queue a paper with create {"path": "paper/put", "identifier": "<identifier>"} '
                    'or create {"path": "paper/put", "title": "<title>"} instead of tagging it'
                ),
            )


# ---------------------------------------------------------------------------
# Public spec
# ---------------------------------------------------------------------------

#: Cap on ``search(view='status', ids=[…])`` — one bulk query, one page.
_STATUS_MAX_IDS = 200

#: Cap on ``get(id=[...])`` — the same 50 the numeric-ref batch uses
#: (:data:`precis.handlers._numeric_ref.BATCH_ID_CAP`), restated here
#: because the slug-addressed handler doesn't share that base class.
_BATCH_ID_CAP = 50

#: Cap on get-triggered DOI ingest mints inside ONE batch call
#: (gr551840 review): the idem key dedupes a repeated DOI but a batch of
#: N distinct unheld DOIs would otherwise mint N jobs in one call —
#: each of which can end on the paid OpenAlex Content leg. Past this
#: many fresh mints a DOI element renders as plain not-ingested with the
#: split-batch hint.
_BATCH_DOI_QUEUE_CAP = 5

#: Cap on a ``put(kind='paper', doi=[...])`` bulk request (gr772778):
#: every element mints a ``paper_ingest`` job row, and a runaway paste
#: is a caller error, not a backlog. Aligned with ``_BATCH_ID_CAP``.
_BATCH_DOI_PUT_CAP = 50

_SUPPORTED_VIEWS = (
    "lookup",
    "bibtex",
    "ris",
    "endnote",
    "abstract",
    "toc",
    "summaries",
    "health",
    "bibliography",
    "log",
    "abbrevs",
    "links",
    "raw",
    "claims",
    "authors",
    "chunks",
    # ``sentences`` is the chunk-scoped numbered-sentence read (gr716229):
    # it renders a ``~N`` / ``~A..B`` selection (a ``pc<id>`` chunk handle
    # rewrites to ``<slug>~<ord>``) with sentence spans numbered s0, s1, …
    # under the anchor splitter, so a measure anchor's ``span: 'sN'`` is
    # verifiable before the run is written. The only view that combines
    # with a ``~lo..hi`` selector (gr725288). Ref-level it refuses with
    # the selector form as its next step.
    "sentences",
    "ops",
    "pdf_link",
    "tables",
    "figures",
    "measures",
    "page_image",
    "read_region",
    "comments",
    # First-class glyph-damage correction records (gr724751) —
    # ``view='corrections'`` lists them; a record also renders under the
    # passage it covers on chunk reads.
    "corrections",
    "retired",
    "tags",
    "dependants",
    # ``status`` delegates to the same fetch-state table the batch get
    # and ``search(view='status', ids=[…])`` serve (gr635828).
    "status",
    # The paper's own reference list — ``paper_bib_entries`` rows (the
    # bib_parse worker's parse) falling back to the raw
    # ``chunk_kind='references'`` chunks (gr725288: ``view='refs'`` was
    # the most-guessed unsupported view; 'bibliography' is the INBOUND
    # citation list, these are OUTBOUND).
    "refs",
    # Supplementary-information records: children on a parent paper,
    # parent pointer on an SI ref (gr725288).
    "si",
)

#: Chunk kinds that always get a figure pointer on read (gr520326).
_FIGURE_CHUNK_KINDS: frozenset[str] = frozenset({"figure", "caption"})

#: Chunk kind of an appended paper note (migration 0262): the
#: ``gripe_comment`` shape applied to papers —
#: ``put(kind='paper', id=<paper>, text='...')`` appends one.
_NOTE_KIND = "paper_note"

#: Notes live in a dedicated ``ord < 0`` band, NOT at ``ord >= 0`` like
#: gripe/todo comments: paper bodies are rewritten in place
#: (``drop_body``/``reextract``/``move_body_to``/restore all
#: ``DELETE ... WHERE ord >= 0`` and re-INSERT at ords 0..M), so an
#: ``ord >= 0`` note would die with the body or collide with a longer
#: re-ingest on the ``(ref_id, ord)`` unique key. The band makes every
#: ``ord >= 0`` body predicate (search, count, TOC, ``has_body``,
#: find-in-ref) exclude notes by construction — migration 0262 widens
#: ``chunks_check`` to admit ``paper_note`` here. ``ord =
#: _NOTE_ORD_BASE + (K - 1)`` keeps ord order == note order; K = 1, 2, …
#: is the caller-facing comment number (``args={'comment': K}``).
_NOTE_ORD_BASE = -1_000_000


def _note_number(c: ChunkRow) -> int:
    """A note chunk's caller-facing comment number K (1-based)."""
    return c.ord - _NOTE_ORD_BASE + 1


def _note_ord(number: int) -> int:
    """The storage ord of note number K, inside the band."""
    return _NOTE_ORD_BASE + number - 1


class _NoteWindow(NamedTuple):
    """A validated note selector: one note, the newest K, or a
    comment-number range ``lo``-``hi`` (``args={'comments': 'A-B'}``)."""

    only: int | None = None
    last: int | None = None
    lo: int | None = None
    hi: int | None = None


#: How far (in ords) a figure pointer may reach for a Marker ``page-N``
#: span when the chunk's own text carries none — ``page_first`` is a
#: TOC-anchor interpolation that drifts badly on image-heavy datasheets
#: (gr520326: 835 claimed vs. ~857 actual), the nearest real span
#: brackets much tighter.
_PAGE_SPAN_WINDOW = 6

#: ``view='read_region'`` extractor identity (gr719555): stored/printed
#: with every reading so a later re-read with a newer version compares.
_READ_REGION_EXTRACTOR = "paper.read_region"
_READ_REGION_VERSION = "1"
_READ_REGION_DPI = 300.0
_READ_REGION_MAX_USD = 0.10
_READ_REGION_PROMPT = (
    "You are reading a crop of a scientific paper page. Transcribe exactly "
    "what is printed: tables as Markdown tables, numbers digit for digit, "
    "Greek letters and symbols as Unicode. Mark any glyph you cannot make "
    "out as [?] rather than guessing. Reply with the transcription only."
)

#: What ``view='page_image'`` may put in the result itself (gr719555).
#: Raster types only — the set the ``/files/blob`` route serves — and a
#: byte cap, because the image rides the tool result base64-encoded and
#: a multimodal client refuses an oversize block. Past either limit the
#: signed link is still the door.
_INLINE_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})
_INLINE_IMAGE_MAX_BYTES = 3 * 1024 * 1024


def _inline_image(
    data: bytes | None, mime: str, missing: str
) -> tuple[tuple[ResponseImage, ...], str]:
    """``(Response.images, body line)`` for one ``page_image`` payload:
    the image when it may travel in the result, else no image and the
    reason, so the caller knows whether to look or to fetch the link."""
    if data is None:
        why = missing
    elif mime not in _INLINE_IMAGE_MIMES:
        why = f"{mime} is not a raster image"
    elif len(data) > _INLINE_IMAGE_MAX_BYTES:
        why = (
            f"{len(data):,} bytes is over the inline cap "
            f"({_INLINE_IMAGE_MAX_BYTES:,} bytes)"
        )
    else:
        return (
            (ResponseImage(data=data, mime=mime),),
            f"image: in this result's image block ({mime}, {len(data):,} bytes)",
        )
    return (), f"image: not inline — {why}; fetch the url"


# Tunable knobs for the nearest-match suggester. The cutoff (0.6 of
# difflib's SequenceMatcher ratio) is deliberately conservative — it
# accepts ``wang2020stat`` → ``wang2020state`` (one missing char,
# ratio≈0.96) but rejects ``foo`` → ``wang2020state`` (ratio≈0.05),
# avoiding spurious "did you mean?" prompts when the agent is querying
# an obviously-different slug.
_SUGGEST_TOP_N = 3
_SUGGEST_CUTOFF = 0.6
# Hard cap on how many slugs we pull into memory for the close-match
# scan. At 30 chars per slug × 5K papers, that's ~150 KB of strings —
# well within the budget for an error path. If the corpus grows past
# this, the suggester silently truncates to the most-recent N papers
# (``list_refs`` orders by ``updated_at DESC``); that's a reasonable
# locality bias and keeps the worst-case cost bounded.
_SUGGEST_CORPUS_CAP = 5000

# Title-similarity floor for the DOI-edit guard (gr180189): below this
# Jaccard score, a Crossref-resolved title for the *new* DOI is treated
# as "a different paper" rather than a formatting/normalisation drift.
# Matches ``ProvenanceResult.has_metadata_mismatch``'s title threshold
# in ``precis.ingest.provenance`` — same signal, same cutoff.
_DOI_EDIT_TITLE_MISMATCH_THRESHOLD = 0.6

#: Trigram title-similarity floor for the ``merge_into`` door (gr509659):
#: the same auto-merge cutoff ``dedup._TITLE_AUTO_SIM`` uses — an
#: agent-asserted pair still needs its titles to corroborate the fold.
_MERGE_TITLE_SIM_FLOOR = 0.85
#: A missing year on either side passes the title gate only at
#: near-identical titles — the same relaxation the mint-time stub guard
#: uses (``Store.upsert_stub_paper``). A known-year mismatch always
#: refuses.
_MERGE_UNKNOWN_YEAR_SIM = 0.95

#: The ``edit(args=…)`` door keys, in dispatch order — at most one per
#: call, and never combined with the metadata fields. Every door takes
#: ``args['reason']``. ``keep_pdf`` / ``pdf_sha256`` are *modifiers* —
#: ``keep_pdf`` of ``drop_body`` alone, ``pdf_sha256`` of ``drop_body``,
#: ``reextract`` and ``move_pdf_to`` — they ride the same args dict.
_EDIT_DOOR_ARGS = (
    "retire",
    "redirect_to",
    "merge_into",
    "drop_body",
    "reextract",
    "move_body_to",
    "move_pdf_to",
    "attach_pdf",
    "pdf_pointer",
    "split_body",
    "clear_abstract",
    "convert_to",
    "drop_identifier",
    "move_identifier_to",
    "clear",
    "cite_key",
)

#: First-class ``refs`` columns ``args={'clear': …}`` can blank
#: (gr548255): ``authors`` (jsonb + ``paper_authors`` rows) and ``year``.
#: Clearing is a door, not a field spelling — blank means "keep" for
#: every edit field, ``year`` has no empty value through the schema
#: (``int | None``), and ``authors=[]`` reads as "set an empty byline",
#: not "the byline is unknown".
_CLEARABLE_FIELDS: tuple[str, ...] = ("authors", "year")


# ``_coerce_search_year`` / ``_embed_query_batch`` / ``_hint_args_suffix`` used
# to live here — they're pure ``search()``-only helpers, moved alongside the
# BylineSearch / FusedBlockSearch / PaperSearchResultRenderer collaborators in
# ``_paper_search.py`` (OPEN-ITEMS "Refactor handlers/paper.py::search()").
# ``_dedup_card_hits`` / ``_BROAD_LEG_CAP`` moved there too but are
# re-imported at the top of this module: both are also used by
# ``search_hits()`` below. ``search_hits()``'s ``exclude=`` resolution
# (gr312636) reuses ``resolve_exclude_paper_ids`` from
# ``_exclude_closure.py`` — the same batched resolver ``search()``'s
# single-kind path uses via ``FusedBlockSearch`` — instead of
# ``_normalise_exclude_slug`` per entry.


def _suggest_paper_slugs(slug: str, *, store: Store, kind: str = "paper") -> list[str]:
    """Return up to ``_SUGGEST_TOP_N`` ``kind`` slugs that look like ``slug``.

    Uses :func:`difflib.get_close_matches` with a ratio cutoff that
    rejects far-off matches — see ``_SUGGEST_CUTOFF`` for the rationale.
    Returns an empty list when:

    - the corpus is empty (no papers ingested yet),
    - no slug clears the cutoff (typical when the user types a topic
      string into the slug slot, e.g. ``id='nitrate reduction'``),
    - the typed slug exists exactly (caller should have resolved
      already; defensive no-op).

    The helper does **not** raise; callers always pass the result
    straight into the ``options=`` field of a ``NotFound``. Empty list
    → no ``options:`` line in the rendered envelope, which is exactly
    what we want when there's nothing useful to suggest.

    The candidate fetch projects only ``ref_identifiers.id_value``
    (one join, ~150 KB of strings at the cap) — the scan reads nothing
    but the slug, so the ``list_refs`` projection it replaced (33
    columns including ``meta`` jsonb + a per-row cite_key subquery)
    was pure IO on an error path (gr674691: a batch ``view='bibtex'``
    get paid one corpus scan per element and never answered inside the
    client's 300 s).

    Why a free function (not a method): keeping this off the handler
    makes it independently testable without spinning up a Hub fixture
    and means the same logic could be reused by patent/oracle/conv
    handlers if they grow nearest-match support too.
    """
    if not slug:
        return []
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ri.id_value FROM ref_identifiers ri "
            "JOIN refs r ON r.ref_id = ri.ref_id "
            "WHERE r.kind = %s AND r.retired_at IS NULL "
            "AND ri.id_kind = 'cite_key' "
            "ORDER BY r.updated_at DESC LIMIT %s",
            (kind, _SUGGEST_CORPUS_CAP),
        ).fetchall()
    # Dedupe preserving recency order — a rekeyed ref can carry several
    # cite_key rows and all of them still resolve, but a repeated
    # string in ``candidates`` would suggest the same slug twice.
    candidates = list(dict.fromkeys(str(r[0]) for r in rows if r[0]))
    if not candidates:
        return []
    return difflib.get_close_matches(
        slug,
        candidates,
        n=_SUGGEST_TOP_N,
        cutoff=_SUGGEST_CUTOFF,
    )


# Identifier prefixes the gated ``acquire`` tool accepts in its
# ``identifier=`` slot. Bare DOIs (``10....``, including doi.org URL
# forms) and arXiv ids are inferred without a prefix.
_ACQUIRE_ID_PREFIXES = ("doi", "arxiv", "s2", "pubmed", "pmcid")


def _stub_authors(raw: Any) -> list[dict[str, Any]] | None:
    """Validate supplied stub authors before lookup or mutation."""
    if raw is None:
        return None
    authors = normalize_authors(raw)
    if not authors:
        raise BadInput(
            "authors= contains no usable author names",
            next='create {"path": "paper/put", "title": "<title>", "authors": ["Family, Given"]}'
            "; omit authors= if unknown",
        )
    return authors


def _parse_acquire_identifier(raw: str) -> tuple[str, str] | None:
    """Parse an ``acquire`` identifier into an ``(id_kind, id_value)`` pair.

    Accepts prefixed forms (``doi:10.1/x``, ``arxiv:2401.00001``,
    ``s2:<id>``, ``pubmed:<id>``, ``pmcid:<PMC…>``) and infers bare
    DOIs, URL-form DOIs (``https://doi.org/10.…``, ``doi.org/10.…``),
    and bare arXiv ids. DOI and arXiv values are canonicalised through
    :func:`precis.identity.normalize_doi` / ``normalize_arxiv`` so the
    spellings callers actually paste — ``DOI:10.1/X``, another ``doi:``
    inside the value, a doi.org URL, arXiv URLs and version suffixes —
    collapse to the same ``(kind, canonical)`` pair the
    ``ref_identifiers`` collapse probe and the S2 lookup expect
    (gr484234). A PMCID canonicalises to ``pmc<digits>`` —
    ``pmcid:PMC11089570`` and ``pmcid:11089570`` are the same id, in the
    lowercase form ``ref_identifiers`` stores (gr663681). Returns
    ``None`` when nothing recognisable is found — the caller turns that
    into a ``BadInput`` with a usage hint.
    """
    from precis.identity import normalize_arxiv, normalize_doi

    s = raw.strip()
    if not s:
        return None
    low = s.lower()
    for pfx in _ACQUIRE_ID_PREFIXES:
        if low.startswith(pfx + ":"):
            val = s[len(pfx) + 1 :].strip()
            if pfx == "doi":
                val = normalize_doi(val) or ""
            elif pfx == "arxiv":
                val = normalize_arxiv(val) or ""
            elif pfx == "pmcid":
                digits = re.sub(r"^pmc", "", val, flags=re.IGNORECASE)
                val = f"pmc{digits}" if digits.isdigit() else ""
            if not val:
                return None
            return (pfx, val)
    doi = normalize_doi(s)
    if doi is not None and doi.startswith("10."):
        return ("doi", doi)
    arxiv = normalize_arxiv(s)
    if arxiv is not None:
        return ("arxiv", arxiv)
    return None


def _resolve_context_ref_id(store: Store, raw: int | str) -> int:
    """Coerce ``context_ref_id`` to the ref_id it names.

    The bare ref id is the documented form, but the universal handle is
    the address every read emits, so an agent that pastes
    ``context_ref_id='pa621646'`` should not have to strip the prefix by
    hand (gr623795): ``Store.resolve_handle`` decodes it — a chunk
    handle lands on its owning ref, a merged handle follows the
    tombstone to the live survivor. Anything else is refused here so a
    bad value fails before any write.
    """
    try:
        return int(raw)
    except (TypeError, ValueError):
        pass
    if isinstance(raw, str) and handle_registry.parse(raw) is not None:
        resolved = store.resolve_handle(raw)
        if resolved is not None:
            return resolved.ref_id
        raise BadInput(
            f"acquire: context_ref_id={raw!r} is not a live ref",
            next="omit context_ref_id or pass a live ref id or handle",
        ) from None
    raise BadInput(
        f"acquire: context_ref_id must be an int or a handle, got {raw!r}",
        next="pass the ref id (or its 'pa123'/'me123' handle) where the paper came up",
    )


def _lookup_acquire_metadata(id_kind: str, id_value: str) -> dict[str, Any] | None:
    """Best-effort Semantic Scholar enrichment for a fresh stub.

    Returns the normalised S2 metadata dict (``title`` / ``year`` /
    ``doi`` / ``arxiv_id`` / ``s2_id`` / ...) or ``None`` when S2 has no
    record for the identifier (a genuine not-found). Propagates a
    resolver-side failure — ``S2ResolverError`` from the strict lookup,
    or a plain ``Exception`` when the resolver can't even run (the
    ``semanticscholar`` lib absent/broken in this venv) — so the caller
    can tell "S2 says no such paper" apart from "S2 can't answer right
    now" (gr483930: under the old catch-all-None contract an S2 outage
    reported every real DOI as a hallucinated id). Patched out in tests
    to keep them offline.
    """
    from precis.ingest.semantic_scholar import get_paper_by_id

    if id_kind == "doi":
        return get_paper_by_id(f"doi:{id_value}", propagate=True)
    if id_kind == "arxiv":
        return get_paper_by_id(f"arxiv:{id_value}", propagate=True)
    if id_kind == "s2":
        return get_paper_by_id(id_value, propagate=True)
    # S2's paper endpoint accepts ``PMID:<digits>`` / ``PMCID:<PMC…>``
    # external ids verbatim (the ``pmid:``/``pmcid:`` prefixes the
    # semanticscholar kind's ``_s2_path_id`` passes through). Stored
    # pmcid values are ``pmc<digits>`` — S2 wants the ``PMC`` prefix
    # cased up (gr663681).
    if id_kind == "pubmed":
        return get_paper_by_id(f"pmid:{id_value}", propagate=True)
    if id_kind == "pmcid":
        return get_paper_by_id(f"pmcid:{id_value.upper()}", propagate=True)
    return None


def _lookup_doi_registry(doi: str) -> dict[str, Any] | None:
    """DOI registration-agency fallback for a genuine S2 miss (gr486090).

    Crossref, DataCite, then JaLC via :mod:`precis.ingest.doi_registry` — the
    fetch goes through ``safe_get`` because the DOI is agent-supplied.
    Returns the normalized metadata dict or ``None`` when no registry
    knows the DOI. ``RegistryLookupError`` propagates so the caller can
    mint unverified rather than reject a real DOI over a registry
    outage — the same miss-vs-fault split the S2 leg draws (gr483930).
    Patched out in tests.
    """
    from precis.ingest.doi_registry import resolve_registry_doi

    return resolve_registry_doi(
        doi, mailto=settings.get_str("contact.crossref_mailto") or ""
    )


def _scrub_uncorroborated_s2_doi(id_kind: str, meta: dict[str, Any]) -> dict[str, Any]:
    """Drop an S2-attributed DOI the DOI registries can't corroborate.

    gr710828: ``put(kind='paper', arxiv='1705.07874')`` minted a stub
    carrying ``doi:10.9728/dcs.2024.25.7.1847`` — an unrelated Korean
    journal paper *about* SHAP — because S2's cluster for that arXiv id
    (s2:442e10a3…) mis-merged the foreign DOI into its ``externalIds``.
    Re-asking S2 cannot detect it (``DOI:<that doi>`` resolves back onto
    the same poisoned record), and the stub's DOI alias is not
    decoration: fetch_oa would pull the wrong paper's PDF under it, and
    every later ``doi:`` request would collapse onto this ref.

    So when the caller asked by a *non-DOI* id and the resolved record
    attributes one, corroborate: resolve the DOI at the registries
    (Crossref / DataCite / JaLC — the same fallback the ``doi:`` leg
    already uses) and require the registered work to look like the same
    paper — at least one shared distinctive title token
    (:func:`~precis.utils.title_merge.content_tokens`; the published
    version of a preprint essentially always shares one) and no clear
    first-author disagreement
    (:func:`~precis.utils.title_merge.first_author_agreement`). The
    ``10.48550/arxiv.<id>`` DataCite mint corroborates itself only when
    ``<id>`` is the record's own arXiv id. A registry miss, fault, or
    unjudgeable pair (missing or tokenless titles, unusable bylines)
    ABSTAINS and keeps the DOI — a resolver hiccup is not evidence of a
    mis-merge, the same split gr483930 drew for the S2 leg.

    No-op for ``id_kind='doi'`` (the DOI *is* the requested id) and for
    records carrying none. Returns ``meta`` unchanged when the DOI
    stays, else a copy with ``doi``/``external_ids.DOI`` dropped — the
    caller's dict is never mutated.
    """
    if id_kind == "doi":
        return meta
    doi = str(meta.get("doi") or "").strip()
    if not doi:
        return meta
    if doi.lower().startswith("10.48550/arxiv."):
        # The DataCite mint corroborates itself only when its suffix IS
        # the resolved arXiv id; another preprint's mint is a conflict
        # on its face — two preprint ids on one record — so the alias
        # drops without a registry call (it also can't be vouched for
        # while the registry is down).
        from precis.identity import normalize_arxiv

        want = normalize_arxiv(str(meta.get("arxiv_id") or ""))
        got = normalize_arxiv(doi[len("10.48550/arxiv.") :])
        if want and got:
            if want.lower() == got.lower():
                return meta
            return _drop_s2_doi(meta, doi)
    _reg, reg_title = _registry_disagreement(doi, meta)
    if reg_title is None:
        return meta
    log.info(
        "acquire: dropping registry-uncorroborated DOI %s off the %s record "
        "(registry title %r vs record title %r) — gr710828",
        doi,
        id_kind,
        reg_title,
        meta.get("title"),
    )
    return _drop_s2_doi(meta, doi)


def _drop_s2_doi(meta: dict[str, Any], doi: str) -> dict[str, Any]:
    """Copy of ``meta`` without ``doi`` / ``external_ids.DOI``."""
    out = dict(meta)
    out["doi"] = None
    ext = dict(out.get("external_ids") or {})
    if str(ext.get("DOI") or "").strip().lower() == doi.lower():
        del ext["DOI"]
    out["external_ids"] = ext
    return out


def _registry_disagreement(
    doi: str, meta: dict[str, Any]
) -> tuple[dict[str, Any] | None, str | None]:
    """``(registry record, its title)`` when the registry clearly names
    another work than ``meta``; ``(record, None)`` when the record
    corroborates ``meta``; ``(None, None)`` when inconclusive (no S2
    title, registry miss/fault, tokenless titles, unjudgeable bylines).

    The record returns with the verdict so a caller that already paid for
    the lookup can reuse it: re-asking the registries can miss on the
    second pass and reject a DOI the first pass confirmed (gr710828
    review).
    """
    s2_title = str(meta.get("title") or "").strip()
    if not s2_title:
        return None, None
    try:
        reg = _lookup_doi_registry(doi)
    except Exception:
        return None, None
    reg_title = str((reg or {}).get("title") or "").strip()
    if not reg_title:
        return reg, None
    from precis.utils.title_merge import content_tokens, first_author_agreement

    # DOI acquisition also runs on core-only gateways. Keep this title
    # comparison independent of PDF verification and its optional dependencies.
    reg_tokens = content_tokens(reg_title)
    s2_tokens = content_tokens(s2_title)
    if not reg_tokens or not s2_tokens:
        return reg, None
    if (
        reg_tokens & s2_tokens
        and first_author_agreement(meta.get("authors"), (reg or {}).get("authors"))
        is not False
    ):
        return reg, None
    return reg, reg_title


def _poisoned_s2_cluster_registry(
    meta: dict[str, Any], doi: str
) -> dict[str, Any] | None:
    """The registry record establishing that ``doi``'s S2 cluster belongs
    to another work, else ``None``.

    A ``doi:`` request whose S2 record would also hand the stub other
    ids (arXiv / S2 paperId) while the registry names a different work.
    The DOI echo check can't catch this: S2 resolves ``DOI:<foreign>``
    onto the poisoned cluster (gr710828), and adopting that cluster's
    arXiv / S2 aliases would collapse the DOI onto an unrelated ref.
    Records with no other ids to adopt need no check. The caller reuses
    the returned record as the DOI's own registry verification instead
    of re-asking the registries — a second lookup can miss and reject a
    DOI the first lookup confirmed (gr710828 review).
    """
    if not (meta.get("arxiv_id") or meta.get("s2_id")):
        return None
    reg, disagree = _registry_disagreement(doi, meta)
    return reg if disagree is not None else None


#: Display names for the ``meta.source`` tags ``resolve_registry_doi``
#: returns — surfaced in the acquire response so the caller can see
#: which registry vouched for the DOI.
_REGISTRY_LABELS = {"crossref": "Crossref", "datacite": "DataCite", "jalc": "JaLC"}


class PaperHandler(Handler):
    """Slug-addressed paper handler (read-only bodies; metadata-editable).

    Stored data: each paper is a ``refs`` row with kind='paper' and one
    block per chunk in ``blocks`` (text + optional embedding + density).
    Bibliographic metadata (doi, authors, year, journal, ...) lives in
    ``refs.meta``.
    """

    #: ingest of third-party papers (cfp/datasheet inherit): the agent-write secret gate (dispatch) skips this kind.
    stores_opaque_text: ClassVar[bool] = True

    #: ``get(id='<slug>', q='…')`` is find-in-ref (gr486840) — ``q`` on a
    #: concrete id scans the paper's chunks; ``id=None`` keeps its older
    #: meaning (delegate to ``search``).
    supports_find_in_ref = True

    #: ``edit(id=[...])`` stays inside the handler — its own list door is
    #: the ``args={'clear_stamp': …}`` cohort re-arm; other field edits
    #: refuse a list there with a named per-id call.
    edit_id_list: ClassVar[str] = "native"

    ARGS: ClassVar[dict[str, ArgsSpec]] = {
        # ``get`` reads the ``view='ops'`` slice window only
        # (gr517423: :meth:`_render_ops_view`); the deprecated
        # ``offset``/``limit`` aliases ride along through
        # ``_slice_args.slice_window``. ``ttl_s`` is the
        # ``view='pdf_link'`` token-lifetime knob (gr517423 slice 3).
        # ``view='tables'`` (gr506762): ``args={'table': n|<pc handle>}``
        # renders one table, ``args={'match': 'w1 w2'}`` keeps tables
        # whose header/caption/row labels hold any word.
        "get": ArgsSpec(
            # ``ord`` is ``view='page_image'``'s chunk selector
            # (gr520326): resolve the figure crop / page for the chunk
            # at that ord.
            {
                "meta_key",
                "page",
                "page_size",
                "offset",
                "limit",
                "ttl_s",
                "after_ord",
                "match",
                "table",
                "reading",
                "ord",
                # ``view='links'`` (gr627629): args={'cursor': '<bucket>:
                # <link_id>'} resumes the paged table where the footer's
                # ``next:`` line left off; ``rel``/``of_kind`` filter the
                # edge set like draft's links view.
                "cursor",
                "reason",
                "relation",
                "src_kind",
                "dst_kind",
                "include_structural",
                "count",
                "space",
                "under",
                "endpoint",
                "direction",
                "rel",
                "of_kind",
                # ``view='comments'`` note selectors (gr521094):
                # ``args={'comment': K}`` one note, ``args={'comments':
                # K}`` the newest K, ``args={'comments': 'A-B'}`` a
                # comment-number window.
                "comment",
                "comments",
                # ``id=[…]`` batch door (gr575784/gr575843):
                # ``args={'confirm_bulk': True}`` authorises minting past
                # the per-call DOI queue cap in one call —
                # :meth:`_get_batch`.
                "confirm_bulk",
                # gr740575: ``args={'queue': 'explicit'}`` is the
                # deliberate resubmit the daily-cap answer names —
                # :func:`_queue_doi_ingest` lifts the fleet 24 h cap for
                # it, and the dispatcher forwards the key into
                # ``find_in_ref`` on the ``q=`` path.
                "queue",
                # ``view='read_region'``: page-fraction crop + focusing
                # question for the server-side reading.
                "bbox",
                "question",
            }
        ),
        # Every acquire knob — ``args={'doi': …, 'verify': False}`` is the
        # spelling the slim schema pushes (kind-specific fields ride
        # args=), and acquire's own BadInput hint names verify=/title=.
        # Rejecting them made the advertised recovery path uncallable
        # (gr483930 / gr484234).
        "put": ArgsSpec(
            {
                "pdf_url",
                "identifier",
                "doi",
                "arxiv",
                "title",
                "year",
                "authors",
                "reason",
                "context_ref_id",
                "citation",
                "verify",
                "record_type",
                # restore door (gr517423, slice 2): args={'restore': <one
                # precis-paper-dump/1 slice>, 'target': 'same'|'new',
                # 'handle': <slug for a minted target>} — :meth:`_restore`;
                # args={'restore_abort': True} clears an in-flight
                # restore's meta.restore — :meth:`_restore_abort`.
                "restore",
                "restore_abort",
                "target",
                "handle",
                # upload doors (gr517423, slice 6): args={'pdf_upload_link':
                # True} mints a single-use signed POST URL
                # (:meth:`_mint_pdf_upload_link`); args={'pdf_upload':
                # '<sha>'} queues a paper_pull attach of the staged file
                # (:meth:`_queue_pdf_upload`).
                "pdf_upload_link",
                "pdf_upload",
                # correction-record door (gr724751): args={'correction':
                # {'extracted_span': …, 'corrected_span': …, 'tier': …}}
                # records a first-class glyph-damage correction on the
                # paper — :meth:`_record_correction`.
                "correction",
            }
        ),
        # ``redirect_to`` re-points a retired/merged stub's supersede
        # redirect (:meth:`_repoint_supersede`); ``retire`` soft-deletes a
        # phantom stub, or any live paper with ``force=True``
        # (:meth:`_retire_stub`); ``merge_into`` folds a live
        # duplicate into a named survivor (:meth:`_merge_duplicate_into`);
        # ``clear_stamp`` removes allow-listed worker-retry meta keys
        # so the owning pass re-claims the ref
        # (:meth:`_clear_worker_stamps`); ``drop_body`` / ``move_body_to``
        # / ``split_body`` / ``clear_abstract`` are the wrong-body
        # repair doors (gr514995: :meth:`_drop_body`,
        # :meth:`_move_body_to`, :meth:`_split_body`,
        # :meth:`_clear_abstract`) — ``keep_pdf`` / ``pdf_sha256`` are
        # ``drop_body``'s modifiers (gr513878), not doors of their own;
        # ``reextract`` drops the body, keeps the pdf and queues a
        # ``paper_reextract`` job to re-extract it (gr517423,
        # :meth:`_reextract`; ``pdf_sha256`` rides it too);
        # ``drop_identifier`` removes one named identifier row
        # (:meth:`_drop_identifier`); ``move_identifier_to`` re-homes it
        # onto another live ref (:meth:`_move_identifier_to`); ``clear``
        # blanks a first-class column (``authors``/``year``,
        # :meth:`_clear_fields`); ``pdf_pointer`` re-points
        # ``refs.pdf_sha256`` at a sha the ref's own identifier rows
        # already claim (:meth:`_pdf_pointer`); ``reason`` is the audit
        # string every door writes into its ref_event. Subclass hooks
        # read their own keys via _edit_args.
        "edit": ArgsSpec(
            {
                "redirect_to",
                "retire",
                "force",
                "merge_into",
                "confirm_chunk_pins",
                "clear_stamp",
                "drop_body",
                "reextract",
                "keep_pdf",
                "pdf_sha256",
                "move_body_to",
                "move_pdf_to",
                "attach_pdf",
                "pdf_pointer",
                "split_body",
                "clear_abstract",
                "convert_to",
                "subtype",
                "drop_identifier",
                "move_identifier_to",
                "clear",
                "cite_key",
                "reason",
            }
        ),
        # ``args={'comment': K[, 'restore': True]}`` hides/restores a
        # note (gr521094) — the shared comment-timeline key set.
        "delete": ArgsSpec(tl.DELETE_ARGS_KEYS),
    }

    stamps_recall = True

    #: Empty-corpus message for :meth:`_render_list_papers`. Subclasses
    #: (cfp, datasheet) that don't share paper's ingest pipeline invocation
    #: override this — without it they'd inherit "no papers ingested yet -
    #: use `precis jobs ingest-bundles`", which is paper-pipeline phrasing
    #: that doesn't apply to a spec/evidence-role sibling kind (gr311347 #12).
    _empty_corpus_message: ClassVar[str] = (
        "no papers ingested yet - use `precis jobs ingest-bundles <dir>` to populate"
    )

    spec: ClassVar[KindSpec] = KindSpec(
        kind="paper",
        title="Paper",
        description=(
            "Scientific paper. Addressable by slug (e.g. 'wang2020dopamine') "
            "OR by bare DOI (e.g. '10.1038/nature10352') — `get` and "
            "`search` resolve DOIs transparently. One ref per paper, "
            "blocks per chunk. Ingest PDF bodies with `precis add FILE.pdf` "
            "or drop a PDF into `inbox/papers/` for `precis watch`. "
            "`put` requests stubs or queues `mode='fetch-si'`; it never "
            "writes a body. Use tag / link to classify and "
            "cross-cite."
        ),
        supports_get=True,
        supports_search=True,
        supports_search_hits=True,
        # Paper *bodies* arrive via PDF ingest, never authored from the
        # agent surface. ``put`` exposes stub requests and ``fetch-si``;
        # ``put(kind='paper',
        # doi=… / arxiv=… / title=…)`` requests a paper into the
        # "papers we need" backlog (the fetch_oa worker chases it); it
        # never writes a body. ``edit`` is scoped to *bibliographic
        # metadata* only (authors / year / title / abstract / doi /
        # arxiv) — the repair affordance the web metadata editor drives —
        # plus the ``args=`` doors (merge_into / retire / redirect_to /
        # clear_stamp); it never touches block bodies.
        supports_put=True,
        # ``put`` mints stubs; its one other door is ``mode='fetch-si'``
        # (queue a supplementary-information fetch for an existing paper).
        modes=("fetch-si",),
        # ``put(args={'pdf_url': ...})`` queues a ``paper_pull`` job that
        # builds into this stub, so the paper parents it.
        can_own_jobs=True,
        supports_edit=True,
        supports_tag=True,
        supports_link=True,
        # ``delete`` exists for the note-hide door
        # (``args={'comment': K}``) only — a bare delete still refuses;
        # a paper ref is retired through ``edit(args={'retire': …})``.
        supports_delete=True,
        is_numeric=False,
        id_required=False,
        # A paper is citable evidence — it participates in literature
        # search and is a valid citation source (the citation handler
        # resolves ``source_handle`` against ``kind='paper'``).
        corpus_role="evidence",
        placement="corpus",
        views=_SUPPORTED_VIEWS,
    )

    def __init__(self, *, hub: Hub) -> None:
        if hub.store is None:
            raise InitError("paper: store required")
        self.store = hub.store
        self.embedder = hub.embedder

    # -- acquire: the gated dream stub-mint tool -----------------------------

    def put(
        self,
        *,
        identifier: str | None = None,
        doi: str | list[str] | None = None,
        arxiv: str | None = None,
        title: str | None = None,
        year: int | None = None,
        authors: list[str | dict[str, Any]] | str | None = None,
        reason: str | None = None,
        context_ref_id: int | str | None = None,
        verify: bool = True,
        id: str | int | None = None,
        # ``id=<paper>`` + ``text=`` is the note-append door (gr521094)
        # — declared explicitly, like GripeHandler.put's, so dispatch's
        # strict-kwargs gate admits it instead of dropping it into
        # ``**_kw`` and refusing the call.
        text: str | None = None,
        mode: str | None = None,
        citation: str | None = None,
        tags: list[str] | None = None,
        record_type: str | None = None,
        dry_run: bool | str | None = None,
        args: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Response:
        """Mint a paper **stub** — the agent-facing "I want this paper".

        ``put(kind='paper', id=<stub>, args={'pdf_url': 'https://…'})`` is
        the door for a known-legal PDF the OA fetcher cannot find: it queues
        a ``paper_pull`` job that drops the PDF into the ingest inbox for
        that stub or short held article preview
        (:meth:`_queue_pdf_pull`).

        ``put(kind='paper', id=<slug>, mode='fetch-si')`` is the one other
        door: it queues a supplementary-information fetch for an existing
        paper (:meth:`_queue_si_fetch`).

        ``put(kind='paper', id=<paper>, text='...')`` appends a note to
        the paper — the gripe-comment idiom as ``paper_note`` chunks
        (gr521094, :meth:`_append_note`); it takes no other field in the
        same call.

        ``put(kind='paper', id=<paper>, args={'correction': {...}})``
        records a first-class correction of a glyph-damaged passage
        (gr724751, :meth:`_record_correction`) — extracted span,
        corrected span, tier (``'human-read'`` / ``'inferred'`` /
        ``'confirmed-misprint'``), who read and approved. The record
        renders under the passage on chunk reads and is honoured by the
        pin term check, the draft glyph-cite hint and the measure
        glyph flag; the body text stays as extracted.

        Ingest paper *bodies* with ``precis add FILE.pdf`` or drop a PDF
        into ``inbox/papers/`` for ``precis watch``. Stub requests enter
        the "papers we need" backlog, where the ``fetch_oa`` worker chases
        an OA PDF. Shapes:

            put(kind='paper', doi='10.1038/nature10352')
            put(kind='paper', doi=['10.1038/nature10352', '10.1126/…'])
            put(kind='paper', arxiv='2401.00001', title='…')
            put(kind='paper', title='…')   # title-only backlog stub
            put(kind='paper', citation='Phys. Rev. B 47, 558 (1993)')
            put(kind='paper', id='pa496283', record_type='software')

        ``record_type=`` ('software' | 'dataset', gr514384) types an
        existing *chunkless* record so its whole-ref ``[pa<id>]`` cite is
        legitimate — see :meth:`_set_record_type`.

        ``put(kind='paper', id=<pa>, args={'restore': <one dump slice>,
        'reason': '…'}, dry_run=…)`` is the slice-2 restore door
        (gr517423): it rebuilds a ref's body from the ``view='ops'``
        ``precis-paper-dump/1`` export, sent one slice per call in
        window order — see :meth:`_restore`.

        ``citation=`` checks the corpus for a unique compatible locator.
        On a miss, Crossref tries an exact DOI for known Wiley eLocators
        and falls back to ``query.bibliographic``. One full-confidence
        hit is stubbed by DOI. Weak or tied hits return scored candidates
        when at least one has positive confidence.

        This is a thin adapter over :meth:`acquire` — it folds the
        ``doi=`` / ``arxiv=`` conveniences into the canonical
        ``identifier=`` form and reuses the same S2-enrich →
        ``upsert_stub_paper`` → tag/link path (idempotent: a hit on an
        already-held or already-wanted paper is a no-op).

        ``doi=[...]`` is the bulk door (gr772778): one ``paper_ingest``
        job per DOI — the S2/registry verify runs in the job's
        dispatch, off this call — so a many-DOI request answers at once
        instead of sitting in S2 auto-backoff on the serial server. It
        takes no other field; see :meth:`_queue_doi_ingest_batch`.
        """
        # ``args=`` is the declared extras channel for this handler, so
        # the acquire knobs a caller nests there (the slim-schema spelling)
        # fill any parameter they didn't also set top-level.
        extras = args or {}
        # ``is not None`` (not truthiness): an explicit ``doi=[]`` must
        # reach the batch door's own refusal, not fold away silently.
        doi = doi if doi is not None else extras.get("doi")
        arxiv = arxiv or extras.get("arxiv")
        identifier = identifier or extras.get("identifier")
        title = title or extras.get("title")
        year = year if year is not None else extras.get("year")
        authors = authors if authors is not None else extras.get("authors")
        _stub_authors(authors)
        reason = reason or extras.get("reason")
        context_ref_id = (
            context_ref_id
            if context_ref_id is not None
            else extras.get("context_ref_id")
        )
        citation = citation or extras.get("citation")
        verify = extras.get("verify", verify)
        record_type = (
            record_type if record_type is not None else extras.get("record_type")
        )
        if isinstance(verify, str):
            # ``args=`` values can arrive JSON-stringified from non-slim
            # profiles; "false"/"0"/"no" must not read truthy.
            verify = verify.strip().lower() not in ("false", "0", "no")
        if isinstance(doi, list):
            # ``doi=[...]`` is the bulk door (gr772778): one
            # ``paper_ingest`` job per DOI — the S2/registry verify
            # runs in the job dispatch, off this call. It takes no
            # other field; a combined call is a caller error (same
            # refusal shape as the restore/note doors).
            combined = [
                name
                for name, val in (
                    ("id", id),
                    ("arxiv", arxiv),
                    ("identifier", identifier),
                    ("title", title),
                    ("year", year),
                    ("authors", authors),
                    ("reason", reason),
                    ("context_ref_id", context_ref_id),
                    ("citation", citation),
                    ("record_type", record_type),
                    ("tags", tags),
                    ("mode", mode),
                    ("text", text),
                    ("dry_run", dry_run),
                    ("supporters", _kw.get("supporters")),
                    ("pdf_url", _kw.get("pdf_url")),
                    ("verify", verify if verify is not True else None),
                )
                if val is not None and (not isinstance(val, str) or val.strip())
            ]
            extra_keys = sorted(
                k
                for k in extras
                if k
                not in (
                    "doi",
                    "arxiv",
                    "identifier",
                    "title",
                    "year",
                    "authors",
                    "reason",
                    "context_ref_id",
                    "citation",
                    "verify",
                    "record_type",
                )
            )
            if extra_keys:
                combined.append(f"args keys: {', '.join(extra_keys)}")
            if combined:
                raise BadInput(
                    "a doi=[...] list queues one ingest job per DOI; it "
                    f"does not combine with: {', '.join(combined)}",
                    next='create {"path": "paper/put", "doi": ["10.<registrant>/<suffix>"]}',
                )
            return self._queue_doi_ingest_batch(doi)
        pdf_url = extras.get("pdf_url", _kw.get("pdf_url"))
        pdf_upload_link = extras.get("pdf_upload_link")
        if isinstance(pdf_upload_link, str):
            pdf_upload_link = pdf_upload_link.strip().lower() not in (
                "false",
                "0",
                "no",
                "",
            )
        pdf_upload_sha = extras.get("pdf_upload")
        restore_abort = extras.get("restore_abort")
        if isinstance(restore_abort, str):
            # ``args=`` values can arrive JSON-stringified; "false" must
            # not read truthy (same shape as ``verify`` above).
            restore_abort = restore_abort.strip().lower() not in (
                "false",
                "0",
                "no",
                "",
            )
        if extras.get("restore") is not None or restore_abort:
            if extras.get("restore") is not None and restore_abort:
                raise BadInput(
                    "args['restore'] and args['restore_abort'] are two "
                    "different doors — send them as separate calls",
                    next='create {"path": "paper/put", "id": "<pa-or-slug>", "restore": "<one dump slice>", "reason": "<why>"}',
                )
            # The restore door writes a body, so it shares nothing with
            # the stub-mint fields — a combined call is a caller error.
            combined = [
                name
                for name, val in (
                    ("doi", doi),
                    ("arxiv", arxiv),
                    ("identifier", identifier),
                    ("title", title),
                    ("year", year),
                    ("authors", authors),
                    ("citation", citation),
                    ("record_type", record_type),
                    ("tags", tags),
                    ("mode", mode),
                    ("pdf_url", pdf_url),
                    ("text", text),
                )
                if val is not None and (not isinstance(val, str) or val.strip())
            ]
            if combined:
                door = "restore_abort" if restore_abort else "restore"
                raise BadInput(
                    f"args['{door}'] is a restore door; it does "
                    f"not combine with: {', '.join(combined)}",
                    next='create {"path": "paper/put", "id": "<pa-or-slug>", "restore": "<one dump slice>", "reason": "<why>"}',
                )
            if restore_abort:
                return self._restore_abort(id, extras, dry_run=dry_run)
            return self._restore(id, extras, dry_run=dry_run)
        if pdf_upload_link or pdf_upload_sha is not None:
            # The upload doors queue an attach or mint a staging link —
            # a combined call reads as a stub-mint and would silently
            # drop half the intent.
            combined = [
                name
                for name, val in (
                    ("doi", doi),
                    ("arxiv", arxiv),
                    ("identifier", identifier),
                    ("title", title),
                    ("year", year),
                    ("authors", authors),
                    ("citation", citation),
                    ("record_type", record_type),
                    ("tags", tags),
                    ("mode", mode),
                    ("pdf_url", pdf_url),
                    ("text", text),
                )
                if val is not None and (not isinstance(val, str) or val.strip())
            ]
            if pdf_upload_link and pdf_upload_sha is not None:
                combined.append("pdf_upload_link+pdf_upload")
            if combined:
                raise BadInput(
                    "args['pdf_upload_link'] / args['pdf_upload'] are "
                    f"separate doors; the call does not combine with: "
                    f"{', '.join(combined)}",
                    next='create {"path": "paper/put", "id": "<pa-or-slug>", "pdf_upload_link": true}'
                    " then args={'pdf_upload': "
                    "'<sha256>', 'reason': '<why>'}",
                )
            if pdf_upload_link:
                return self._mint_pdf_upload_link(id)
            return self._queue_pdf_upload(id, pdf_upload_sha, reason, dry_run=dry_run)
        correction_spec = extras.get("correction")
        if correction_spec is not None:
            if id is None:
                raise BadInput(
                    "args['correction'] records a correction on an "
                    f"existing {self.spec.kind}: id= is required",
                    next='create {"path": "paper/put", "id": "<pa>", "correction": {"extracted_span": "…", "corrected_span": "…", "tier": "human-read", "reader": "<who read the PDF>"}}',
                )
            # ``args={'correction': {...}}`` is the glyph-damage
            # correction-record door (gr724751) — first-class
            # ``chunk_corrections`` row, not a note. Exclusive of every
            # other door's fields, same refusal shape as the note door.
            combined = [
                name
                for name, val in (
                    ("text", text),
                    ("doi", doi),
                    ("arxiv", arxiv),
                    ("identifier", identifier),
                    ("title", title),
                    ("year", year),
                    ("authors", authors),
                    ("reason", reason),
                    ("context_ref_id", context_ref_id),
                    ("citation", citation),
                    ("record_type", record_type),
                    ("tags", tags),
                    ("mode", mode),
                    ("pdf_url", pdf_url),
                    ("dry_run", dry_run),
                )
                if val is not None and (not isinstance(val, str) or val.strip())
            ]
            if combined:
                raise BadInput(
                    "args['correction'] records a passage correction; it "
                    f"does not combine with: {', '.join(combined)}",
                    next='create {"path": "paper/put", "id": "<pa>", "correction": {"extracted_span": "…", "corrected_span": "…", "tier": "human-read", "reader": "<who read the PDF>"}}',
                )
            return self._record_correction(id=id, spec=correction_spec)
        note_text = text
        if id is not None and note_text is not None:
            # ``put(id=<paper>, text='...')`` appends a paper_note
            # (gr521094) — the gripe comment idiom on papers. Every
            # other door's fields would be silently dropped by the
            # append, so the combined call refuses and names the doors.
            if not isinstance(note_text, str) or not note_text.strip():
                raise BadInput(
                    f"appending a note to {self.spec.kind} id={id!r} "
                    "requires non-empty text=",
                    next=f"{render_verb('put', self.spec.kind, id=id, text='your note')}",
                )
            combined = [
                name
                for name, val in (
                    ("doi", doi),
                    ("arxiv", arxiv),
                    ("identifier", identifier),
                    ("title", title),
                    ("year", year),
                    ("authors", authors),
                    ("reason", reason),
                    ("context_ref_id", context_ref_id),
                    ("citation", citation),
                    ("record_type", record_type),
                    ("tags", tags),
                    ("mode", mode),
                    ("pdf_url", pdf_url),
                    ("dry_run", dry_run),
                    ("supporters", _kw.get("supporters")),
                )
                if val is not None and (not isinstance(val, str) or val.strip())
            ]
            if combined:
                raise BadInput(
                    "text= on an existing paper appends a note; it does "
                    f"not combine with: {', '.join(combined)}",
                    next=f"{render_verb('put', self.spec.kind, id=id, text='your note')}",
                )
            return self._append_note(id=id, text=note_text.strip())
        if authors is not None and (
            pdf_url is not None or mode is not None or record_type is not None
        ):
            raise BadInput(
                "authors= applies only to minting a stub; it cannot combine "
                "with pdf_url=, mode= or record_type=",
                next='create {"path": "paper/put", "title": "<title>", "authors": ["Family, Given"]}; '
                'for an existing paper: create {"path": "paper/edit", "id": "<pa-or-slug>", "authors": ["Family, Given"]}',
            )
        if tags:
            if pdf_url is not None or mode is not None:
                raise BadInput(
                    "tags= applies only to minting a stub (doi=/arxiv=/title=); "
                    'tag an existing paper with create {"path": "paper/tag", "id": "<id>", "add": []}',
                    next='create {"path": "paper/tag", "id": "<slug-or-paN>", "add": ["<tag>"]}',
                )
            # Validate before minting so a bad tag leaves no stub behind.
            Tag.normalize_filter(tags, kind="paper")
        if pdf_url is not None:
            return self._queue_pdf_pull(id, pdf_url)
        if mode is not None:
            if mode != "fetch-si":
                raise BadInput(
                    f"{render_verb('put', self.spec.kind)} only supports mode='fetch-si', "
                    f"got {mode!r}",
                    options=["fetch-si"],
                    next=f"{render_verb('put', self.spec.kind, id='<slug>', mode='fetch-si')}",
                )
            return self._queue_si_fetch(id)
        if record_type is not None:
            # Whole-record cite typing (gr514384): declare an existing
            # chunkless paper a ``software``/``dataset`` record so its
            # whole-ref ``[pa<id>]`` cite is legitimate. Exclusive of the
            # stub-mint fields — a mint that also wants typing comes back
            # typed by the registry itself, or is typed after it lands.
            combined = [
                name
                for name, val in (
                    ("doi", doi),
                    ("arxiv", arxiv),
                    ("identifier", identifier),
                    ("title", title),
                    ("citation", citation),
                )
                if val is not None and str(val).strip()
            ]
            if combined:
                raise BadInput(
                    "record_type= types an existing record; it does not "
                    f"combine with stub-mint field(s): {', '.join(combined)}",
                    next='create {"path": "paper/put", "id": "<slug-or-paN>", "record_type": "software"}',
                )
            return self._set_record_type(
                id, record_type, supporters=_kw.get("supporters"), tags=tags
            )
        # ``put`` mints stubs; it never writes a body. A caller passing
        # ``text=`` without an existing paper's id is either trying to
        # rewrite a body or dropped the id on a note — reject loudly
        # rather than silently drop the text into ``_kw``. Bodies arrive
        # through the PDF ingest pipeline.
        if text is not None:
            raise Unsupported(
                "paper does not support put with text= — ingest PDF bodies "
                "with `precis add FILE.pdf` or drop a PDF into `inbox/papers/` "
                'for `precis watch`; create {"path": "paper/put"} requests stubs or '
                "queues mode='fetch-si', never writes bodies",
                next=f"to append a note to an existing paper: "
                f"{render_verb('put', self.spec.kind, id='<slug>', text='your note')}",
            )
        ident = identifier.strip() if identifier and identifier.strip() else None
        if (
            ident is None
            and not (doi and doi.strip())
            and citation
            and citation.strip()
        ):
            from precis.ingest import crossref_citation as _cc

            held = self._citation_held_hit(citation.strip())
            if held is not None:
                return self.acquire(
                    context_ref_id=context_ref_id,
                    reason=reason,
                    tags=tags,
                    authors=authors,
                    _existing=held,
                )
            cands = _cc.resolve_citation(
                citation.strip(),
                settings.get_str("contact.crossref_mailto") or "",
            )
            hit = _cc.pick_unambiguous(cands)
            if hit is None:
                return Response(body=_render_citation_candidates(citation, cands))
            doi = str(hit["doi"])
        if ident is None:
            if doi and doi.strip():
                ident = f"doi:{doi.strip()}"
            elif arxiv and arxiv.strip():
                ident = f"arxiv:{arxiv.strip()}"
        if ident is None and not (title and title.strip()):
            raise BadInput(
                'create {"path": "paper/put"} mints a stub - pass "doi": "<doi>", '
                '"arxiv": "<arxiv>", "identifier": "<identifier>" '
                '(doi:/arxiv:/s2:/pubmed:/pmcid:), "citation": "<citation>", '
                "or title=",
                next='create {"path": "paper/put", "doi": "10.1038/nature10352"}',
            )
        return self.acquire(
            identifier=ident,
            title=title,
            year=year,
            authors=authors,
            reason=reason,
            context_ref_id=context_ref_id,
            verify=verify,
            tags=tags,
        )

    def _citation_held_hit(self, citation: str) -> Ref | None:
        """Return the unique live locator hit compatible with the citation."""
        from precis.ingest import crossref_citation as _cc

        parsed = _cc.parse_citation(citation)
        volume, page = parsed.get("volume"), parsed.get("page")
        if not volume or not page:
            return None
        year = int(parsed["year"]) if "year" in parsed else None
        journal = parsed["journal"]
        matches = [
            ref
            for ref in self.store.find_papers_by_locator(volume=volume, page=page)
            if (year is None or ref.year is None or year == ref.year)
            and _cc.journal_matches(journal, str((ref.meta or {}).get("journal") or ""))
        ]
        return matches[0] if len(matches) == 1 else None

    def _queue_doi_ingest_batch(self, raw_dois: list[Any]) -> Response:
        """``put(kind='paper', doi=[...])`` — the bulk-request door (gr772778).

        One ``paper_ingest`` job per DOI: the S2 + registry verify runs
        in the job's dispatch, off this call — the inline resolve is
        what made a burst of single ``doi=`` puts sit in S2
        auto-backoff for minutes on the serial server. No network here:
        normalize the list, look up held/tombstoned DOIs in bounded
        queries, mint the job rows. ``origin='put'`` rides the
        unbounded deliberate lane — the rolling-24h cap counts
        ``discovered_via='get'`` mints only.
        """
        from precis.workers.job_types import paper_ingest

        if not raw_dois:
            raise BadInput(
                "doi=[] is empty",
                next='create {"path": "paper/put", "doi": ["10.<registrant>/<suffix>"]}',
            )
        if len(raw_dois) > _BATCH_DOI_PUT_CAP:
            raise BadInput(
                f"doi=[...] takes at most {_BATCH_DOI_PUT_CAP} DOIs, "
                f"got {len(raw_dois)} — split the list",
                next='create {"path": "paper/put", "doi": ["10.<registrant>/<suffix>"]}',
            )
        # Validate every element before minting anything — a bad member
        # leaves no half-queued batch behind (the tag-validation rule).
        dois: list[str] = []
        seen: set[str] = set()
        for i, raw in enumerate(raw_dois):
            doi = _queueable_doi(raw.strip()) if isinstance(raw, str) else None
            if doi is None:
                raise BadInput(
                    f"doi=[...] element {i} is not a DOI (got {raw!r}) — "
                    "every element must resolve to a DOI; arxiv=, "
                    "identifier= and title= take single puts",
                    next='create {"path": "paper/put", "doi": ["10.<registrant>/<suffix>"]}',
                )
            if doi not in seen:
                seen.add(doi)
                dois.append(doi)
        held = self.store.find_paper_refs_by_identifiers_bulk(dois)
        # Match _maybe_resolve_doi: prefer an arXiv alias for a DataCite
        # DOI, then check the explicit DOI alias for DOI-only records.
        doi_fallbacks = {
            f"doi:{doi}": doi
            for doi in dois
            if doi not in held and detect_identifier_scheme(doi) == "arxiv"
        }
        for (
            identifier,
            fallback_ref_id,
        ) in self.store.find_paper_refs_by_identifiers_bulk(doi_fallbacks).items():
            held[doi_fallbacks[identifier]] = fallback_ref_id
        lines: list[str] = []
        job_ids: list[int] = []
        n_fresh = n_held = n_skipped = 0
        for doi in dois:
            ref_id = held.get(doi)
            if ref_id is not None:
                n_held += 1
                lines.append(f"  {doi}  already held — pa{ref_id}")
                continue
            tomb = _retired_paper_id_for_doi(self.store, doi)
            if tomb is not None:
                n_skipped += 1
                lines.append(
                    f"  {doi}  resolves only to a deleted paper "
                    f"(pa{tomb}) — restore with "
                    f"{render_verb('edit', 'paper', id=f'pa{tomb}', args={'retire': False, 'reason': '<why>'})}"
                )
                continue
            outcome = paper_ingest.ensure_queued(self.store, doi, origin="put")
            if outcome.state in ("queued", "reused"):
                assert outcome.job_id is not None
                job_ids.append(outcome.job_id)
                n_fresh += outcome.state == "queued"
                verb = (
                    "queued"
                    if outcome.state == "queued"
                    else "ingest job already queued/running —"
                )
                lines.append(f"  {doi}  {verb} jo{outcome.job_id}")
            elif outcome.state == "blocked":
                n_skipped += 1
                detail = f" ({outcome.error})" if outcome.error else ""
                lines.append(
                    f"  {doi}  last attempt ended STATUS:{outcome.status} at "
                    f"{outcome.finished_at}{detail} (jo{outcome.job_id}) — "
                    f"not requeueing inside the "
                    f"{paper_ingest.REQUEUE_WINDOW_HOURS}h window"
                )
            else:
                # 'capped' is unreachable on the put lane (the daily cap
                # counts get-origin mints only) but stay honest if the
                # contract ever widens.
                n_skipped += 1
                lines.append(f"  {doi}  not queued ({outcome.state})")
        head = f"{len(dois)} DOI(s): {n_fresh} queued"
        if len(job_ids) > n_fresh:
            head += f", {len(job_ids) - n_fresh} already queued"
        if n_held:
            head += f", {n_held} already held"
        if n_skipped:
            head += f", {n_skipped} skipped"
        follow_up = ""
        if job_ids:
            if _kind_read_permitted("job"):
                follow_up = render_next_section(
                    [
                        (
                            f"{render_verb('get', 'job', id=job_ids)}",
                            "poll the ingest jobs",
                        )
                    ]
                )
            else:
                follow_up = "\nRetry the paper read in a few minutes."
        return Response(
            body=head + "\n" + "\n".join(lines) + follow_up,
            ref_id=job_ids[0] if job_ids else None,
        )

    def _queue_pdf_pull(self, id: str | int | None, pdf_url: Any) -> Response:
        """Queue a ``paper_pull`` job feeding an agent-supplied PDF URL to a
        stub or short held article preview. Refuses other complete refs; the job fetches (``safe_stream``) and drops PDF + sidecar
        in the ingest inbox — the MCP server fetches nothing."""
        from urllib.parse import urlsplit

        from precis.workers.job_types import paper_pull

        example = (
            'create {"path": "paper/put", "id": "<slug>", "pdf_url": "https://…/x.pdf"}'
        )
        if id is None or (isinstance(id, str) and not id.strip()):
            raise BadInput("pdf_url needs id=<paper slug>", next=example)
        url = pdf_url.strip() if isinstance(pdf_url, str) else ""
        if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).netloc:
            raise BadInput(
                f"pdf_url must be an http(s) URL, got {pdf_url!r}", next=example
            )
        if (bad := paper_pull.blocked_host(url)) is not None:
            raise BadInput(
                f"pdf_url host {bad} is a shadow library; not fetched",
                next="use a publisher, repository or author-hosted open copy",
            )
        slug, ref_id = self._resolve_paper_slug(id)
        problem = paper_pull.target_problem(self.store, ref_id, allow_preview=True)
        if problem is not None:
            raise BadInput(
                f"{slug} {problem}",
                next="pdf_url feeds a paper that still needs a PDF or a "
                "body (a sha-less or bodiless ref); "
                'get {"path": "paper/get", "id": "<id>"} to check its state',
            )
        hub = self.hub if self.hub is not None else Hub(store=self.store)
        resp = hub.sibling("job").put(
            job_type=paper_pull.JOB_TYPE,
            executor="job_inproc",
            parent_id=ref_id,
            params={"ref_id": ref_id, "url": url},
            idem_key=paper_pull.idem_key(ref_id, url),
        )
        state = "already queued" if getattr(resp, "reused", False) else "queued"
        return Response(
            body=(
                f"{state}: PDF pull for {slug} from {url} - a worker fetches it "
                "(size-capped, %PDF-checked) and drops it in the ingest inbox "
                "with a sidecar naming this stub; the watcher then attaches the "
                "body. The outcome lands on the paper's meta.paper_pull."
            )
        )

    def _mint_pdf_upload_link(self, id: str | int | None) -> Response:
        """``put(args={'pdf_upload_link': True})`` — a single-use signed
        upload URL for a paper stub (gr517423 slice 6). precis_web stages
        the POSTed bytes under ``PRECIS_UPLOAD_STAGING``; nothing is
        attached until the agent comes back with
        ``args={'pdf_upload': '<sha>'}``.
        """
        from precis import file_links
        from precis import secrets as vault
        from precis.ingest import pdf_upload as _uploads
        from precis.workers.job_types import paper_pull

        example = (
            'create {"path": "paper/put", "id": "<slug>", "pdf_upload_link": true}'
        )
        if id is None or (isinstance(id, str) and not id.strip()):
            raise BadInput("pdf_upload_link needs id=<paper slug>", next=example)
        slug, ref_id = self._resolve_paper_slug(id)
        problem = paper_pull.target_problem(self.store, ref_id)
        if problem is not None:
            raise BadInput(
                f"{slug} {problem}",
                next="pdf_upload_link feeds a paper that still needs a PDF "
                "or a body (a sha-less or bodiless ref); "
                'get {"path": "paper/get", "id": "<id>"} to check its state',
            )
        _uploads.require_uploads_dir()
        base = (
            vault.get_secret(file_links.WEB_BASE_URL_SECRET, store=self.store) or ""
        ).rstrip("/")
        if not base:
            raise Unsupported(
                "PRECIS_WEB_BASE_URL is not set — the deployment's web "
                "origin is unset, so the upload link would come back "
                "path-only and nothing could POST to it (gr681313)",
                next="operator: set the web origin with `precis secret set "
                "PRECIS_WEB_BASE_URL <origin>` or on /secrets, then retry "
                f"{example}",
            )
        token = file_links.mint("put", file_links.UPLOAD_SHA, ref_id, store=self.store)
        exp = file_links.parse(token).exp
        path = f"/files/upload/{ref_id}?t={token}"
        url = f"{base}{path}"
        expires = datetime.fromtimestamp(exp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines: list[str] = [
            f"# {slug} — PDF upload link",
            f"url: {url}",
            f"expires: {expires} (single use — one upload per link)",
            f"max bytes: {_uploads.MAX_UPLOAD_BYTES} · must start with %PDF",
            "",
            f"curl -f --data-binary @paper.pdf -H 'Content-Type: application/pdf' "
            f"'{url}'",
            "",
            "then attach the sha256 the POST answers:",
            f"{render_verb('put', 'paper', id=str(slug), pdf_upload='<sha256>', reason='<why>')}",
        ]
        return Response(body="\n".join(lines))

    def _queue_pdf_upload(
        self,
        id: str | int | None,
        sha_arg: Any,
        reason: Any,
        *,
        dry_run: bool | str | None,
    ) -> Response:
        """``put(args={'pdf_upload': '<sha256>'})`` — attach a staged
        upload to a body-less stub: queue ``paper_pull`` with the staged
        file as its source (same ``check_pdf`` gate + inbox drop as a
        fetched URL). The sha must name a staging the upload route
        recorded under ``PRECIS_UPLOAD_STAGING`` — anything else refuses
        toward the mint door."""
        from precis.ingest import pdf_upload as _uploads
        from precis.workers.job_types import paper_pull

        example = 'create {"path": "paper/put", "id": "<slug>", "pdf_upload": "<sha256>", "reason": "<why>"}'
        if id is None or (isinstance(id, str) and not id.strip()):
            raise BadInput("pdf_upload needs id=<paper slug>", next=example)
        sha = sha_arg.strip().lower() if isinstance(sha_arg, str) else ""
        if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            raise BadInput(
                f"args['pdf_upload'] must be the sha256 the upload POST "
                f"answered, got {sha_arg!r}",
                next=example,
            )
        slug, ref_id = self._resolve_paper_slug(id)
        self._require_reason(
            str(reason or ""), "pdf_upload", self.spec.kind, slug, arg="<sha256>"
        )
        problem = paper_pull.target_problem(self.store, ref_id)
        if problem is not None:
            raise BadInput(
                f"{slug} {problem}",
                next="pdf_upload attaches to a paper that still needs a PDF "
                "or a body (a sha-less or bodiless ref); "
                'get {"path": "paper/get", "id": "<id>"} to check its state',
            )
        _uploads.require_uploads_dir()
        staged = _uploads.staged_upload_path(sha, ref_id=ref_id)
        if staged is None:
            raise BadInput(
                f"no staged upload named {sha[:16]}… for {slug} — the sha "
                "must come from the upload POST's answer (stagings are bound "
                "to their token's ref and swept after 24 h)",
                next=f"{render_verb('put', 'paper', id=str(slug), pdf_upload_link=True)}",
            )
        if dry_run:
            return Response(
                body=(
                    f"dry run: would queue a paper_pull job attaching staged "
                    f"upload {sha[:16]}… ({staged}) to {slug} — check_pdf "
                    "identity gate, inbox drop, pdf_uploaded ref_event"
                )
            )
        hub = self.hub if self.hub is not None else Hub(store=self.store)
        resp = hub.sibling("job").put(
            job_type=paper_pull.JOB_TYPE,
            executor="job_inproc",
            parent_id=ref_id,
            params={"ref_id": ref_id, "upload_sha": sha, "reason": reason},
            idem_key=paper_pull.idem_key(ref_id, f"upload:{sha}"),
        )
        state = "already queued" if getattr(resp, "reused", False) else "queued"
        return Response(
            body=(
                f"{state}: attach staged upload {sha[:16]}… to {slug} — a "
                "paper_pull job re-checks the target, gates the file on the "
                "same identity checks as a fetched URL, and drops it in the "
                "ingest inbox for the watcher to fold. The outcome lands on "
                "meta.paper_pull and a pdf_uploaded ref_event."
            )
        )

    def _queue_si_fetch(self, id: str | int | None) -> Response:
        """Flag a paper so the ``fetch_oa`` lane's SI pass discovers and fetches
        its supplementary information. Writes ``meta.si_fetch`` only — the MCP
        server fetches nothing (no Marker, no inbox here)."""
        from precis.store.si_links import request_si_fetch

        if id is None or (isinstance(id, str) and not id.strip()):
            raise BadInput(
                "mode='fetch-si' needs id=<paper slug>",
                next='create {"path": "paper/put", "id": "<slug>", "mode": "fetch-si"}',
            )
        slug, ref_id = self._resolve_paper_slug(id)
        with self.store.pool.connection() as conn:
            status, parent = request_si_fetch(conn, ref_id, by="agent")
            if status == "is_supplement":
                assert parent is not None
                raise BadInput(
                    f"{slug} is itself supplementary information of "
                    f"{parent[1] or parent[0]}",
                    next=f"{render_verb('put', 'paper', id=str(parent[1] or parent[0]), mode='fetch-si')}",
                )
            conn.commit()
        state = "already queued" if status == "pending" else "queued"
        return Response(
            body=(
                f"{state}: supplementary-information fetch for {slug} — the "
                "fetch worker discovers it on its next tick; each SI PDF found "
                "becomes its own paper ref linked to this one and cites as it. "
                "The outcome lands on the paper "
                '(get {"path": "paper/get", "id": "<id>", "view": "log"}: si_found / si_none / si_blocked / si_error).'
            )
        )

    def _set_record_type(
        self,
        id: str | int | None,
        record_type: Any,
        *,
        supporters: Any = None,
        tags: list[str] | None = None,
    ) -> Response:
        """``put(kind='paper', id=<slug-or-paN>, record_type=…)`` — declare
        an existing **chunkless** paper a whole-record cite
        (``'software'`` | ``'dataset'``, gr514384).

        Typing is what makes the ``[pa<id>]`` whole-ref cite legitimate:
        a record has no passage to quote, so there is no ``[pc<id>]`` to
        drill to. The write goes through
        :meth:`Store.update_paper_fields` (``meta`` merge + a
        ``metadata_edited`` ref_event), never a raw UPDATE. Idempotent —
        re-declaring the same type is a no-op ack; correcting a wrong
        auto-typed value (DataCite/Crossref registration) is the same
        call."""
        _refuse_system_dream(tags, kind=self.spec.kind, verb="put")
        rt = str(record_type).strip().lower()
        if rt not in RECORD_TYPES:
            raise BadInput(
                f"record_type= takes 'software' or 'dataset', got {record_type!r}",
                options=sorted(RECORD_TYPES),
                next='create {"path": "paper/put", "id": "<slug-or-paN>", "record_type": "software"}',
            )
        if supporters:
            # A record carries no passage, so it can never ground a claim
            # hub's supporter — claims about the software's behaviour
            # still need a passage (a README, a paper) behind [pc<id>].
            raise BadInput(
                "record_type= does not take supporters= — a record has no "
                "passage to ground a claim hub on",
                next="cite the record whole as [pa<id>]; ground the claim "
                "on a passage supporter ([pc<id>] of a README or paper)",
            )
        if id is None or (isinstance(id, str) and not id.strip()):
            raise BadInput(
                "record_type= types an existing paper record — pass id=<slug-or-paN>",
                next='create {"path": "paper/put", "id": "pa496283", "record_type": "software"}',
            )
        slug, ref_id = self._resolve_paper_slug(id)
        n_body = self.store.chunks.count_chunks(ref_id)
        if n_body:
            # Strict zero-body-chunks eligibility (gr514384): a paper
            # with passages stays on the passage rules — the whole-paper
            # hint is exactly what should keep firing for it.
            raise BadInput(
                f"{slug} has {n_body} passage{'s' if n_body != 1 else ''} — "
                "record_type= is only for a record with no passages",
                next="cite a finding hub [fi<id>] grounded on a passage "
                "([pc<id>]) instead",
            )
        ref = self.store.get_ref(kind=self.spec.kind, id=ref_id)
        prior = record_type_of(ref.meta if ref is not None else None)
        handle = handle_registry.format_handle(self.spec.kind, ref_id)
        if prior == rt:
            return Response(
                body=f"{slug} is already typed record_type='{rt}' — "
                f"cite whole as [{handle}]; no passages"
            )
        self.store.update_paper_fields(
            ref_id, meta_patch={"record_type": rt}, source="mcp-edit"
        )
        if tags:
            apply_tag_ops(self.store, self.spec.kind, ref_id, tags=tags, untags=None)
        return Response(
            body=(
                f"{slug} typed record_type='{rt}' — its whole-ref cite "
                f"[{handle}] is legitimate (no passages); exports emit "
                f"@{rt} and the whole-paper lint skips it"
            )
        )

    def _restore_expected_pin(self, id: str | int | None) -> int | None:
        """The optional ``id=`` pin on the restore call: the ref_id the
        caller *believes* the dump is for. ``pa<N>`` / a bare int may name
        a gone ref (``target='new'`` exists to rebuild one); any other
        spelling goes through slug resolution and must resolve."""
        if id is None or (isinstance(id, str) and not id.strip()):
            return None
        if isinstance(id, int):
            return id
        parsed = handle_registry.parse(str(id).strip())
        if parsed is not None:
            kind, is_chunk, pk = parsed
            if is_chunk or kind != self.spec.kind:
                raise BadInput(
                    f"restore id {id!r} is not a {self.spec.kind!r} ref handle",
                    next=f"{render_verb('put', self.spec.kind, id=f'<{self.spec.kind} handle or slug>', restore='<slice>')}",
                )
            return pk
        _slug, ref_id = self._resolve_paper_slug(str(id).strip())
        return ref_id

    def _restore(
        self,
        id: str | int | None,
        extras: dict[str, Any],
        *,
        dry_run: bool | str | None,
    ) -> Response:
        """``put(args={'restore': <slice>})`` — rebuild a ref from a
        ``precis-paper-dump/1`` slice (gr517423, slice 2).

        One transaction per slice inside ``_body_op_tx``; the writes live
        in :func:`precis.ingest.paper_dump.restore_slice`. The handler
        owns the ref_events: ``paper_restore_slice`` on every slice,
        ``paper_restored`` on the completing one. ``dry_run`` runs the
        whole thing under a savepoint and rolls it back.
        """
        from precis.ingest import paper_dump

        example = f"{render_verb('put', self.spec.kind, id='<pa-or-slug>', restore='<one dump slice>', reason='<why>')}"
        raw: Any = extras["restore"]
        if isinstance(raw, str):
            text = raw.strip()
            if text.startswith("```"):
                # A pasted fenced block: take the fence's contents.
                text = (
                    text.split("\n", 1)[1].rsplit("```", 1)[0] if "\n" in text else text
                )
            try:
                raw = json.loads(text)
            except json.JSONDecodeError as exc:
                raise BadInput(
                    f"args['restore'] is not a parseable dump slice: {exc}",
                    next=example,
                ) from exc
        reason = extras.get("reason")
        dry = normalize_dry_run(dry_run) is not None
        if not dry and not (reason and str(reason).strip()):
            raise BadInput(
                "args['restore'] needs args['reason'] — the ref_events carry it",
                next=example,
            )
        expected = self._restore_expected_pin(id)
        target = extras.get("target") or "same"
        handle = extras.get("handle")
        with _body_op_tx(self.store, "restore") as conn:
            report = paper_dump.restore_slice(
                conn,
                raw,
                target=str(target).strip(),
                handle=str(handle).strip() if handle is not None else None,
                kind=self.spec.kind,
                expected_ref_id=expected,
                dry=dry,
            )
            if not dry:
                self.store.append_event(
                    report.ref_id,
                    source="agent",
                    event="paper_restore_slice",
                    payload={
                        "window": list(report.window),
                        "inserted": report.inserted,
                        "kept": report.kept,
                        "replaced": report.replaced,
                        "chunks_done": report.chunks_done,
                        "chunks_total": report.chunks_total,
                        "reason": reason,
                    },
                    conn=conn,
                )
                if report.completed:
                    self.store.append_event(
                        report.ref_id,
                        source="agent",
                        event="paper_restored",
                        payload={
                            "dump_body_sha": (raw.get("manifest") or {}).get("body_sha")
                            if isinstance(raw, dict)
                            else None,
                            "chunks": report.chunks_total,
                            "cards": report.cards_total,
                            "identifiers": report.identifiers_total,
                            "links": report.links_written + report.links_kept,
                            "skipped_links": report.links_skipped,
                            "skipped_identifiers": report.skipped_identifiers,
                            "not_carried": report.not_carried,
                            # gr517423 review R1: dumped trust stamps are
                            # never written raw — the door restamps; this
                            # is the record of what changed.
                            "restamped": len(report.links_restamped),
                            "restamped_links": report.links_restamped,
                            "reason": reason,
                        },
                        conn=conn,
                    )
        return Response(body=self._render_restore_ack(report))

    def _restore_abort(
        self,
        id: str | int | None,
        extras: dict[str, Any],
        *,
        dry_run: bool | str | None,
    ) -> Response:
        """``put(args={'restore_abort': True})`` — clear ``meta.restore``
        on a ref whose restore was abandoned or whose dump went stale
        (gr517423, slice 2). The chunk rows the run inserted are deleted;
        chunks that predate the restore stay, and a retired target —
        including a just-minted one — stays retired.
        """
        from precis.ingest import paper_dump

        example = f"{render_verb('put', self.spec.kind, id='<pa-or-slug>', restore_abort=True, reason='<why>')}"
        reason = extras.get("reason")
        dry = normalize_dry_run(dry_run) is not None
        if not dry and not (reason and str(reason).strip()):
            raise BadInput(
                "args['restore_abort'] needs args['reason'] — the ref_events carry it",
                next=example,
            )
        ref_id = self._restore_expected_pin(id)
        if ref_id is None:
            raise BadInput(
                "restore_abort needs id= naming the ref its restore is in flight on",
                next=example,
            )
        with _body_op_tx(self.store, "restore_abort") as conn:
            info = paper_dump.restore_abort(conn, ref_id, kind=self.spec.kind, dry=dry)
            progress = info["progress"]
            if not dry:
                self.store.append_event(
                    ref_id,
                    source="agent",
                    event="paper_restore_aborted",
                    payload={
                        "dump_ref_id": progress.get("dump_ref_id"),
                        "chunks_done": progress.get("chunks_done"),
                        "chunks_total": progress.get("chunks_total"),
                        "chunks_removed": info["chunks_removed"],
                        "chunks_live": info["chunks_live"],
                        "reason": reason,
                    },
                    conn=conn,
                )
        done = progress.get("chunks_done") or 0
        total = progress.get("chunks_total") or 0
        lead = "DRY RUN (no write) — would abort" if dry else "aborted"
        verb = "would be" if dry else "were"
        stays = f"{info['chunks_live']} chunk(s) that predate the restore stay"
        if info["retired"]:
            stays += " (the ref stays retired)"
        body = (
            f"{lead} the in-flight restore on {info['handle']}: "
            f"meta.restore {'would be ' if dry else ''}cleared "
            f"(frontier was {done}/{total} chunk(s))\n"
            f"{info['chunks_removed']} chunk(s) the run inserted {verb} "
            f"removed; {stays}"
        )
        return Response(body=body)

    @staticmethod
    def _render_restore_ack(report: Any) -> str:
        """The restore ack: the window, the per-ord counts, then either the
        next window to send or the completion line with the link tally."""
        lo, hi = report.window
        lead = (
            f"DRY RUN (no write) — would restore {report.handle}"
            if report.dry
            else f"restored {report.handle}"
        )
        parts = [
            f"{lead} slice window [{lo}, {hi}): "
            f"{report.inserted} chunk(s) inserted, {report.kept} kept"
            + (f", {report.replaced} replaced" if report.replaced else "")
            + ("; ref un-retired" if report.unretired else "")
        ]
        if report.completed:
            line = (
                f"complete: body_sha verified — {report.handle}'s body "
                f"matches the dump; {report.links_written} link(s) written"
            )
            if report.links_kept:
                line += f", {report.links_kept} already present"
            if report.links_skipped:
                line += f", {len(report.links_skipped)} skipped"
            parts.append(line)
            parts += [
                f"- skipped {s.get('relation')} link "
                f"pa{s.get('src_ref_id')}→pa{s.get('dst_ref_id')}: "
                f"{s.get('reason')}"
                for s in report.links_skipped
            ]
            parts += [
                f"- trust restamped on link {r['link_id']} "
                f"(dump link {r.get('dump_link_id')}): {r['was']} → {r['now']}"
                for r in report.links_restamped
            ]
        else:
            parts.append(
                f"progress: {report.chunks_done}/{report.chunks_total} "
                "chunks restored — send the slice whose window starts "
                f"at {report.chunks_done}"
            )
        parts += [
            f"- skipped identifier {i.get('id_kind')}={i.get('id_value')}: "
            f"{i.get('reason')}"
            for i in report.skipped_identifiers
        ]
        if report.not_carried:
            parts.append(f"not carried: {', '.join(report.not_carried)}")
        return "\n".join(parts)

    def acquire(
        self,
        *,
        identifier: str | None = None,
        title: str | None = None,
        year: int | None = None,
        authors: list[str | dict[str, Any]] | str | None = None,
        reason: str | None = None,
        context_ref_id: int | str | None = None,
        verify: bool = True,
        tags: list[str] | None = None,
        explicit: bool = True,
        _existing: Ref | None = None,
        **_kw: Any,
    ) -> Response:
        """Queue a missing paper for fetch — the shared stub-mint impl.

        Agent-facing spelling is ``put(kind='paper', …)`` (see
        :meth:`put`); this method does the work. A dream (or anyone)
        notices the corpus keeps citing a paper it doesn't hold and mints
        a **stub** so the existing fetch pipeline takes over
        (`gr690614` §Acquire) — never ingests inline, no
        download, no Marker, in the dream turn.

        1. Resolve ``identifier`` (``doi:``/``arxiv:``/``s2:``/
           ``pubmed:``/``pmcid:`` or a bare DOI/arXiv id) and
           best-effort enrich via S2 — a DOI also gets a registration-
           agency year cross-check, the registry being authoritative
           for what the DOI names (gr722127).
        2. Idempotently upsert a stub ``paper`` ref (identifier-collapse:
           a hit on an already-held or already-wanted paper short-circuits
           to a no-op), tagged ``DREAM:acquire`` with ``meta.set_by='dream'``.
           When the identifier's resolved title names a *held* paper that never
           recorded this id, the stub folds into that survivor and the
           call resolves to it
           (:func:`precis.ingest.dedup.fold_stub_into_held_twin`,
           gr784146).
        3. Link it from ``context_ref_id`` (provenance) when supplied —
           a ref id or its universal handle (``pa621646``; a chunk
           handle lands on its owning ref).

        Downstream is automatic: an explicit acquire is a "fetch NOW"
        signal, so the stub is pinned to the head of the ``fetch_oa``
        queue (``Store.pin_stub_for_fetch``: ``prio=1``/
        ``meta.prio_by='acquire'`` + an ``oa_requeued`` stamp that lifts a
        backed-off stub for one immediate retry) and claimed on the
        worker's next pass; auto-discovered stubs instead earn their
        place via ``stub_rank``. No OA copy → the stub waits on the
        ``precis stubs`` required-papers backlog. Minting is additive and
        reversible (soft-delete) — a runaway dream can at worst enqueue
        stubs, never blow a budget on downloads. The legacy in-process
        dream loop's gated ``acquire`` tool (``PRECIS_DREAM_ACQUIRE``)
        retired when the dreamers consolidated onto ``claude -p`` + MCP
        ``dream_agent``.

        ``verify`` (default ``True``): an unrecognised identifier (S2
        returns no metadata — for a DOI, Crossref and DataCite are asked
        before refusing, since S2's index lags fresh records and skips
        whole registries; gr486090) is rejected with :class:`BadInput`
        so a hallucinated DOI/arXiv ID never lands on the "Papers we
        need" backlog. Pass ``verify=False`` for a known-real preprint
        no index carries yet, or when the resolvers are unreachable —
        resolver outages mint with ``meta.acquire_unverified=True`` for
        a later re-check.
        """
        new_authors = _stub_authors(authors)
        has_identifier = bool(identifier and identifier.strip())
        has_title = bool(title and title.strip())
        if _existing is None and not has_identifier and not has_title:
            raise BadInput(
                "acquire requires identifier= (doi/arxiv/s2/pubmed/pmcid) or title=",
                next="acquire(identifier='doi:10.1/x', reason='cited 5x in cluster')",
            )
        _refuse_system_dream(tags, kind="paper", verb="acquire")

        id_pair: tuple[str, str] | None = None
        if has_identifier:
            assert identifier is not None
            id_pair = _parse_acquire_identifier(identifier)
            if id_pair is None:
                raise BadInput(
                    f"acquire: unrecognised identifier {identifier!r}",
                    next=(
                        "use 'doi:10...', 'arxiv:2401.00001', 's2:<id>', "
                        "'pubmed:<id>', or 'pmcid:<PMC…>' "
                        "(or pass title= for a backlog-only stub)"
                    ),
                )

        # Validate the provenance ref up-front so a bad id fails before
        # any write (kind-agnostic — context may be a paper or a memory;
        # a universal handle like 'pa621646' resolves to its ref id).
        ctx_id: int | None = None
        if context_ref_id is not None:
            ctx_id = _resolve_context_ref_id(self.store, context_ref_id)
            if ctx_id not in self.store.fetch_refs_by_ids(
                [ctx_id], include_deleted=False
            ):
                raise BadInput(
                    f"acquire: context_ref_id={ctx_id} is not a live ref",
                    next="omit context_ref_id or pass a live ref id",
                )

        if _existing is not None:
            with self.store.tx() as conn:
                pinned = self._apply_paper_request(
                    _existing.id, ctx_id, reason, explicit=explicit, conn=conn
                )
            if tags:
                apply_tag_ops(self.store, "paper", _existing.id, tags=tags, untags=None)
            body = (
                f"acquire: already tracked paper id=pa{_existing.id} (nothing minted)"
            )
            if new_authors is not None:
                body += " " + _existing_paper_authors_hint(_existing.id, new_authors)
            if pinned:
                body += " (pinned to front of fetch queue)"
            if ctx_id is not None:
                body += f" ← linked from ref {ctx_id}"
            return Response(
                body=body + _render_tracked_paper(_existing), ref_id=_existing.id
            )

        # Best-effort S2 enrichment → a meaningful stub. Failure is fine.
        # ``year`` arrives as a caller hint (e.g. from put(kind='paper',
        # year=…)); S2 overrides it when it has one, else the hint stands —
        # except for a DOI, where the registration-agency cross-check below
        # can override S2's year (gr722127).
        stub_title = title.strip() if title and title.strip() else None
        identifiers: list[tuple[str, str]] = [id_pair] if id_pair else []
        unverified = False
        resolver_err: Exception | None = None
        s2_meta: dict[str, Any] | None = None
        registry_meta: dict[str, Any] | None = None
        meta: dict[str, Any] | None = None
        s2_down = False
        # Set when the DOI-registry year cross-check below replaces S2's
        # year — the value names the registry that vouched (gr722127).
        year_registry_source: str | None = None
        if id_pair is not None:
            try:
                meta = _lookup_acquire_metadata(*id_pair)
            except Exception as exc:
                # A resolver fault (S2 unreachable, rate-limited, broken
                # client) is NOT evidence the identifier is wrong —
                # mint the stub marked unverified instead of rejecting a
                # real DOI as "hallucinated" (gr483930).
                meta = None
                resolver_err = exc
            if meta and id_pair[0] == "doi":
                # S2's cluster for this DOI may belong to another work
                # (gr710828): adopt none of its aliases then. The registry
                # record that established the mismatch doubles as the
                # DOI's own verification — reuse it below instead of
                # re-asking the registries, whose second lookup can miss
                # and reject an already-confirmed DOI.
                poisoned_reg = _poisoned_s2_cluster_registry(meta, id_pair[1])
                if poisoned_reg is not None:
                    log.info(
                        "acquire: doi %s resolved to a mismatched S2 cluster "
                        "(registry names %r) — using the registry record",
                        id_pair[1],
                        (poisoned_reg.get("title") or ""),
                    )
                    meta = None
                    registry_meta = poisoned_reg
            if meta:
                meta = _scrub_uncorroborated_s2_doi(id_pair[0], meta)
                # Lazy import mirrors ``_lookup_acquire_metadata`` above —
                # ``semanticscholar`` is gated behind the ``[paper]``
                # extra, and a successful ``meta`` here already proves
                # the module imported cleanly in that call.
                from precis.ingest.semantic_scholar import s2_stub_meta

                s2_meta = s2_stub_meta(meta, now=datetime.now(UTC))
                stub_title = stub_title or (meta.get("title") or None)
                raw_year = meta.get("year")
                year = int(raw_year) if isinstance(raw_year, int) else year
                for kind_key, meta_key in (
                    ("doi", "doi"),
                    ("arxiv", "arxiv_id"),
                    ("s2", "s2_id"),
                ):
                    val = meta.get(meta_key)
                    if val:
                        pair = (
                            kind_key,
                            str(val).lower() if kind_key == "doi" else str(val),
                        )
                        if pair not in identifiers:
                            identifiers.append(pair)
                # S2's externalIds cluster also carries PubMed / PMC
                # aliases — register them so a later ``pubmed:`` /
                # ``pmcid:`` / bare ``PMC…`` lookup collapses onto this
                # stub instead of minting a twin (gr663681).
                external = meta.get("external_ids") or {}
                pubmed_raw = external.get("PubMed")
                if pubmed_raw and str(pubmed_raw).strip().isdigit():
                    pair = ("pubmed", str(pubmed_raw).strip())
                    if pair not in identifiers:
                        identifiers.append(pair)
                pmc_raw = external.get("PubMedCentral") or external.get(
                    "PubMedCentralID"
                )
                if pmc_raw:
                    pmc_digits = re.sub(
                        r"^pmc", "", str(pmc_raw).strip(), flags=re.IGNORECASE
                    )
                    if pmc_digits.isdigit():
                        pair = ("pmcid", f"pmc{pmc_digits}")
                        if pair not in identifiers:
                            identifiers.append(pair)
                if id_pair[0] == "doi":
                    # Year cross-check against the DOI's registration
                    # agency (gr722127): S2's index is a secondary source
                    # and its year can be wrong — S2 says 1999 for
                    # Feynman's 1982 "Simulating physics with computers"
                    # (10.1007/BF02650179), minting the cite key
                    # ``feynman99``. The registry is authoritative for
                    # what the DOI names; when it vouches for the same
                    # title its year wins. A registry fault or a
                    # non-matching title keeps S2's year. Only an S2 year
                    # is cross-checked: with none there is nothing to
                    # correct, so the requested DOI costs no registry call.
                    crosscheck = None
                    if isinstance(meta.get("year"), int):
                        try:
                            crosscheck = _lookup_doi_registry(id_pair[1])
                        except Exception:
                            crosscheck = None
                    if crosscheck is not None:
                        from precis.ingest._text_norm import best_jaccard

                        score, _, _ = best_jaccard(
                            str(meta.get("title") or ""),
                            str(crosscheck.get("title") or ""),
                        )
                        if score >= _DOI_EDIT_TITLE_MISMATCH_THRESHOLD:
                            reg_year = crosscheck.get("year")
                            if isinstance(reg_year, int):
                                year = reg_year
                                year_registry_source = str(
                                    crosscheck.get("source") or ""
                                )
            elif resolver_err is not None:
                # The resolver could not answer at all (S2 outage, 429
                # storm, broken client) — mint anyway, marked unverified.
                # Rejecting here reports real identifiers as
                # "hallucinated" and loses the request entirely; the stub
                # is the "fetch NOW" the caller asked for and the fetch
                # cascade's non-S2 legs don't need this lookup
                # (gr483930). A DOI still gets the registry check: a
                # Crossref/DataCite hit verifies it without S2 (gr489237
                # — a gateway with no S2 client minted every DOI
                # unverified).
                s2_down = True
                if id_pair[0] == "doi":
                    try:
                        registry_meta = _lookup_doi_registry(id_pair[1])
                    except Exception:
                        registry_meta = None
                if registry_meta is not None:
                    resolver_err = None
                else:
                    unverified = True
            else:
                # A genuine S2 "no such paper" — not an outage. S2's
                # index lags fresh records and misses whole registries
                # (DataCite proceedings like LIPIcs), so for a DOI ask
                # the registration agencies before rejecting (gr486090).
                # A ``None`` meta can also be a poisoned S2 cluster
                # dropped above — that branch already stashed the
                # registry record, so don't ask again here.
                if id_pair[0] == "doi" and registry_meta is None:
                    try:
                        registry_meta = _lookup_doi_registry(id_pair[1])
                    except Exception as exc:
                        # Same rule as the S2 leg: a registry fault is
                        # not evidence the identifier is wrong.
                        resolver_err = exc
                if resolver_err is not None:
                    unverified = True
                elif registry_meta is not None:
                    pass  # verified by a registry; fields applied below
                elif verify and not has_title:
                    # Strict path: caller gave us only an identifier and
                    # neither S2 nor (for a DOI) any registration agency
                    # knows it — a *genuine* not-found, not an outage
                    # (resolver faults mint unverified above). The safe
                    # default is to reject hallucinated identifiers, and
                    # let the caller pass ``verify=False`` for known-real
                    # niche / brand-new papers, or add a ``title=`` hint
                    # that converts this from "validate-or-reject" into
                    # "validate-best-effort" (the title path means the
                    # operator can still recognise the stub by hand).
                    kind_key, val = id_pair
                    via = (
                        "Semantic Scholar or the DOI registries"
                        if kind_key == "doi"
                        else "Semantic Scholar"
                    )
                    raise BadInput(
                        f"acquire: identifier {identifier!r} did not resolve "
                        f"via {via} — likely a hallucinated or mistyped ID",
                        # Name the spelling that actually reaches the
                        # handler: these knobs ride ``args=`` on the slim
                        # MCP schema (gr483930 — the bare ``verify=False``
                        # wording sent callers into the args= key
                        # rejection).
                        next=(
                            f"verify {kind_key}:{val} on doi.org / arxiv.org, "
                            f"OR {render_verb('put', 'paper', args={'identifier': identifier, 'title': '<best-known title>'})}"
                            f" "
                            "to mint a stub that resolves best-effort, OR "
                            f"{render_verb('put', 'paper', identifier=identifier, verify=False)}"
                            f" if you know "
                            "the paper is real"
                        ),
                    )
                elif verify and has_title:
                    # We had a title hint, so the operator can still find
                    # this in the "Papers we need" tab even though we
                    # couldn't auto-confirm the identifier. Mark
                    # unverified.
                    unverified = True

        if registry_meta is not None:
            stub_title = stub_title or (registry_meta.get("title") or None)
            raw_year = registry_meta.get("year")
            year = int(raw_year) if isinstance(raw_year, int) else year
            reg_doi = registry_meta.get("doi")
            if reg_doi:
                pair = ("doi", str(reg_doi).lower())
                if pair not in identifiers:
                    identifiers.append(pair)

        twin_doi_of: int | None = None
        for _k, _v in identifiers:
            if _k != "doi":
                continue
            from precis.identity import doi_twins

            if self.store.find_ref_by_identifier("doi", _v, kind="paper") is not None:
                break
            for _twin in doi_twins(_v):
                twin_doi_of = self.store.find_ref_by_identifier(
                    "doi", _twin, kind="paper"
                )
                if twin_doi_of is not None:
                    break
            break

        stub_authors = (
            new_authors
            or (meta or {}).get("authors")
            or (registry_meta or {}).get("authors")
        )
        # The resolver's own byline is the fold's author evidence — a
        # supplied hint may seed the cite key but can't outvote what the
        # DOI/arXiv actually names (a matching hint would mask a
        # conflicting resolver author and force a wrong merge).
        resolver_authors = (meta or {}).get("authors") or (registry_meta or {}).get(
            "authors"
        )
        resolved_title = ((registry_meta or meta or {}).get("title") or "").strip()
        with self.store.tx() as conn:
            ref_id, created = self.store.upsert_stub_paper(
                identifiers=identifiers,
                title=stub_title,
                year=year,
                # Supplied or S2/registry authors seed the cite_key —
                # a real surname beats a title word.
                authors=stub_authors,
                set_by="dream",
                s2_meta=s2_meta,
                refuse_retired=True,
                conn=conn,
            )
            if (
                resolved_title
                and (
                    held_twin := self._fold_stub_into_held_twin(
                        ref_id,
                        resolved_title=resolved_title,
                        stub_authors=stub_authors,
                        resolver_authors=resolver_authors,
                        conn=conn,
                    )
                )
                is not None
            ):
                # gr784146: the paper is already held in full under a
                # record that never recorded this id — resolve to it.
                ref_id, created = held_twin, False
            if not created:
                # The hit came through one alias (say the S2 id of a stub
                # minted from a citation list); register the others this
                # ask resolved. fetch_oa reads the arXiv id from
                # ref_identifiers, so without it the arXiv leg never runs
                # for that stub (gr711568). The derived cross-scheme
                # spelling lands too — a DOI-spelled ask still leaves the
                # bare arXiv alias fetch_oa's claim reads.
                from precis.identity import arxiv_doi_aliases

                self.store.insert_ref_identifiers(
                    ref_id,
                    [
                        (k, v, "dream")
                        for k, v in [*identifiers, *arxiv_doi_aliases(identifiers)]
                    ],
                    conn=conn,
                )
            # Tag the provenance only on a fresh stub — never slap
            # DREAM:acquire onto a paper the corpus already holds in full.
            if created:
                self.store.add_tag(
                    ref_id,
                    Tag.closed("DREAM", "acquire"),
                    set_by="agent",
                    conn=conn,
                )
                if unverified:
                    # Open tag so the operator can filter the
                    # "Papers we need" tab to un-validated stubs;
                    # the worker fetch cascade still tries them.
                    self.store.add_tag(
                        ref_id,
                        Tag.open("acquire:unverified"),
                        set_by="agent",
                        conn=conn,
                    )
                    # meta marker for the later re-check pass; carries
                    # the resolver failure's reason when the unverified
                    # mint was an outage, not an unresolvable id.
                    from psycopg.types.json import Jsonb

                    patch: dict[str, Any] = {"acquire_unverified": True}
                    if resolver_err is not None:
                        patch["acquire_unverified_reason"] = str(resolver_err)[:300]
                    conn.execute(
                        "UPDATE refs SET meta = meta || %s::jsonb WHERE ref_id = %s",
                        (Jsonb(patch), ref_id),
                    )
                if meta:
                    # The upsert only uses authors to choose the cite key.
                    # Persist the verified S2 byline before workers can fetch
                    # the body and take this paper out of the stub queue.
                    s2_patch: dict[str, Any] = {}
                    journal = meta.get("journal")
                    if isinstance(journal, str) and journal.strip():
                        s2_patch["journal"] = journal.strip()
                    if year_registry_source:
                        # The registry's year replaced S2's in the mint
                        # (gr722127) — leave the provenance on the stub.
                        s2_patch["acquire_year_registry"] = year_registry_source
                    self.store.update_paper_fields(
                        ref_id,
                        authors=meta.get("authors") or None,
                        meta_patch=s2_patch,
                        source="acquire:s2",
                        authors_source="s2",
                        conn=conn,
                    )
                if registry_meta is not None:
                    # A registry-resolved stub is verified — carry the
                    # bibliographic fields onto it: authors column plus
                    # journal/abstract meta, and ``acquire_registry`` as
                    # provenance. No ``s2_enriched_at`` stamp — the stub
                    # stays claimable for stub_rank's real S2 enrich once
                    # S2's index catches up.
                    reg_patch: dict[str, Any] = {}
                    reg_source = str(registry_meta.get("source") or "")
                    if reg_source:
                        reg_patch["acquire_registry"] = reg_source
                    journal = registry_meta.get("journal")
                    if isinstance(journal, str) and journal.strip():
                        reg_patch["journal"] = journal.strip()
                    # Whole-record cite fields (gr514384): a DataCite
                    # Software/Dataset or a Crossref dataset/software DOI
                    # carries ``record_type`` (and the record's ``version``
                    # / ``publisher`` / typed ``entry_type``) through to
                    # the stub's meta, so it registers already citable
                    # whole — no second ``put(record_type=…)`` needed.
                    for key in ("record_type", "version", "publisher", "entry_type"):
                        val = registry_meta.get(key)
                        if isinstance(val, str) and val.strip():
                            reg_patch[key] = val.strip()
                    abstract = registry_meta.get("abstract")
                    if isinstance(abstract, str) and abstract.strip():
                        reg_patch["abstract"] = abstract.strip()
                    self.store.update_paper_fields(
                        ref_id,
                        authors=registry_meta.get("authors") or None,
                        meta_patch=reg_patch,
                        source=f"acquire:{reg_source or 'registry'}",
                        # ``paper_authors.source`` has no ``datacite``
                        # tier — the generic ``pdf`` tier is the
                        # sanctioned fallback for programmatic writers.
                        authors_source=(
                            "crossref" if reg_source == "crossref" else "pdf"
                        ),
                        conn=conn,
                    )
                if new_authors is not None:
                    self.store.update_paper_fields(
                        ref_id,
                        authors=new_authors,
                        source="mcp-put",
                        authors_source="human",
                        conn=conn,
                    )
            pinned = self._apply_paper_request(
                ref_id, ctx_id, reason, explicit=explicit, conn=conn
            )

        if tags:
            # gr492998: ``put(kind='paper', doi=…, tags=[…])`` is the
            # obvious spelling; tag the stub (minted or already tracked).
            apply_tag_ops(self.store, "paper", ref_id, tags=tags, untags=None)

        state = "minted stub" if created else "already tracked"
        parts = [f"acquire: {state} paper id=pa{ref_id}"]
        if new_authors is not None:
            if created:
                parts.append(f"(stored {len(new_authors)} supplied authors)")
            else:
                parts.append(_existing_paper_authors_hint(ref_id, new_authors))
        if resolver_err is not None:
            # Say what failed and what clears the flag (gr489237): the
            # fetch runs either way, and S2 enrichment or a landed PDF
            # flips the stub to verified.
            parts.append(
                "(identifier not verified yet — "
                f"{type(resolver_err).__name__}: {str(resolver_err)[:80]}; "
                "tagged acquire:unverified until S2 enrichment or the "
                "fetch confirms it)"
            )
        if registry_meta is not None:
            reg_label = _REGISTRY_LABELS.get(
                str(registry_meta.get("source") or ""), "a DOI registry"
            )
            s2_state = "S2 unavailable" if s2_down else "S2 has no record"
            parts.append(f"(identifier verified via {reg_label} — {s2_state})")
        if twin_doi_of is not None and not created and twin_doi_of == ref_id:
            parts.append(f"(twin DOI of pa{ref_id}, nothing minted)")
        if pinned:
            parts.append("(pinned to front of fetch queue)")
        if identifiers:
            parts.append("(" + ", ".join(f"{k}:{v}" for k, v in identifiers) + ")")
        if ctx_id is not None:
            parts.append(f"← linked from ref {ctx_id}")
        body = " ".join(parts)

        # On a collapse hit (the identifier was already known), point the
        # caller straight at the existing paper — so re-requesting a paper
        # we already hold/want returns *the paper*, not just a bare
        # "already tracked id=N". Held papers (with a PDF) say so; stubs
        # report that the fetch is still pending.
        if not created:
            existing = self.store.fetch_refs_by_ids([ref_id]).get(ref_id)
            if existing is not None:
                body += _render_tracked_paper(existing)

        return Response(body=body, ref_id=ref_id)

    def _apply_paper_request(
        self,
        ref_id: int,
        ctx_id: int | None,
        reason: str | None,
        *,
        explicit: bool,
        conn: Any,
    ) -> bool:
        """Record provenance and give pending paper requests a fetch retry."""
        if ctx_id is not None:
            self.store.add_link(
                src_ref_id=ctx_id,
                dst_ref_id=ref_id,
                relation="related-to",
                set_by="agent",
                meta={"acquire_reason": reason} if reason else None,
                conn=conn,
            )
        # An explicit acquire means "fetch this NOW" — pin it to the
        # head of the fetch_oa queue (fresh mint AND re-request of a
        # still-pending stub alike; the re-stamp also lifts a stub out
        # of fetch backoff for one immediate retry). Auto-discovered
        # stubs instead earn their prio via stub_rank. No-op on a
        # collapse hit onto an already-held paper.
        # ``explicit=False`` (auto-discovery callers — quest lit-fetch)
        # keeps the 24 h re-stamp guard so a periodic re-request can't
        # re-arm the bypass on a stub that was just tried (gr453859);
        # an explicit ask always re-stamps (gr510430).
        return self.store.pin_stub_for_fetch(
            ref_id,
            conn=conn,
            restamp_min_hours=(None if explicit else ACQUIRE_RESTAMP_MIN_HOURS),
        )

    def _fold_stub_into_held_twin(
        self,
        ref_id: int,
        *,
        resolved_title: str,
        stub_authors: Any,
        resolver_authors: Any,
        conn: Any,
    ) -> int | None:
        """Merge a just-resolved stub into its held title twin (gr784146)."""
        from precis.ingest.dedup import fold_stub_into_held_twin

        return fold_stub_into_held_twin(
            self.store,
            ref_id,
            resolved_title=resolved_title,
            stub_authors=stub_authors,
            resolver_authors=resolver_authors,
            source="acquire:title-twin",
            conn=conn,
        )

    # -- get -----------------------------------------------------------------

    def find_in_ref(
        self,
        *,
        id: Any = None,
        q: Any = None,
        view: Any = None,
        context: Any = None,
        queue: Any = None,
        _queue_budget: list[int] | None = None,
    ) -> Response:
        """``get(id='<slug>', q='…')`` — matching passages inside one paper.

        A ``~A..B`` chunk-range suffix scopes the scan to that range;
        ``id=None`` keeps ``get``'s older delegation to ``search`` so the
        bare ``get(kind='paper', q='…')`` shape doesn't regress
        (gr486840). cfp/datasheet inherit this unchanged.

        ``queue`` is the raw ``args={'queue': …}`` value — the
        dispatcher forwards it because this signature declares the
        kwarg (gr740575); :func:`_queue_explicit_value` reads the
        'explicit' spelling out of it (the retired 'bounded' opt-in is
        accepted as the default it now is — gr819220). ``_queue_budget``
        is the per-batch mint counter (:data:`_BATCH_DOI_QUEUE_CAP`) the
        list form threads into each element's unheld-DOI queue door —
        private, one mutable slot.
        """
        from precis.handlers._find_in_ref import find_preflight, find_response

        if id is None:
            # The established bare-q shape: rank papers, not find-in-ref.
            # A blank q falls back to the list view exactly as the get
            # path below does.
            if q is None or not str(q).strip():
                return self._render_list_papers()
            if view is not None:
                raise BadInput(
                    "view= doesn't combine with a bare-q get — the q is a "
                    "search query here",
                    next=f"{render_verb('search', self.spec.kind, q=str(q).strip())}",
                )
            return self.search(q=str(q).strip())
        if isinstance(id, list):
            # ``get(id=[...], q='…')`` maps find-in-ref over the batch —
            # the same per-id fan-out ``_get_batch`` gives a view.
            if not str(q or "").strip():
                raise BadInput(
                    "find-in-ref needs q= on a batch",
                    next=(
                        f"{render_verb('get', self.spec.kind, id=['<id>'], q='your query')}"
                    ),
                )
            if len(id) > _BATCH_ID_CAP:
                from precis.handlers._numeric_ref import _id_batch_next

                raise BadInput(
                    f"id=[...] takes at most {_BATCH_ID_CAP} ids, got {len(id)}",
                    next=_id_batch_next(
                        "get",
                        self.spec.kind,
                        id,
                        extra=f", q={str(q).strip()!r}",
                    ),
                )
            blocks: list[str] = []
            queue_budget = (
                _queue_budget if _queue_budget is not None else [_BATCH_DOI_QUEUE_CAP]
            )
            for elem in id:
                try:
                    blocks.append(
                        self.find_in_ref(
                            id=elem,
                            view=view,
                            q=q,
                            queue=queue,
                            _queue_budget=queue_budget,
                        ).body
                    )
                except NotFound:
                    blocks.append(_batch_paper_miss(str(elem), kind=self.spec.kind))
                except Gone:
                    blocks.append(f"{elem}  deleted")
            return Response(
                body=(
                    f"# {len(id)} {self.spec.kind}s (batch find, "
                    f"q={str(q).strip()!r})\n\n" + "\n\n".join(blocks)
                ),
                result_count=len(id),
            )
        find_preflight(kind=self.spec.kind, id=id, view=view, q=q)
        # gr819220: the unheld-DOI miss itself queues — no opt-in. The
        # kind gate keeps the door off cfp/datasheet, whose read a
        # ``paper_ingest`` stub can never satisfy.
        queues = view is None and self.spec.kind == "paper"
        try:
            raw_id = _maybe_resolve_doi(self.store, str(id), kind=self.spec.kind)
        except NotFound:
            queued = _queue_doi_ingest(
                self.store,
                str(id),
                budget=_queue_budget,
                queue=queues,
                explicit=_queue_explicit_value(queue),
            )
            if queued is not None:
                return queued
            not_held = _viewed_doi_not_held(str(id), view=view, kind=self.spec.kind)
            if not_held is not None:
                return not_held
            raise
        slug, chunk_spec, path_view, s_window = _parse_paper_id(raw_id, self.spec.kind)
        if path_view is not None or s_window is not None:
            raise BadInput(
                f"q= (find-in-ref) doesn't combine with a /{path_view or 'sentences'} path",
                next=f"{render_verb('get', self.spec.kind, id=str(slug), q=str(q).strip())}",
            )
        ref = resolve_live_slug_ref(
            self.store,
            kind=self.spec.kind,
            id=slug,
            next_hint=f"{render_verb('search', self.spec.kind, q='your query')} to find existing",
        )
        if chunk_spec is not None and chunk_spec[0] < 0:
            raise BadInput(
                "find-in-ref scans body chunks, not the synthetic card "
                f"chunk (~{chunk_spec[0]})",
                next=f"{render_verb('get', self.spec.kind, id=str(slug), q=str(q).strip())}",
            )
        pos_range = chunk_spec if chunk_spec is not None else None
        if pos_range is not None:
            chunks = self.store.chunks.list_chunks_for_ref(ref.id, pos_range=pos_range)
            if not chunks:
                raise _blocks_range_not_found(
                    self.store, ref, pos_range[0], pos_range[1]
                )
        else:
            chunks = self.store.chunks.list_chunks_for_ref(ref.id)
        return find_response(
            kind=ref.kind,
            display=_pa(ref),
            chunks=chunks,
            q=str(q).strip(),
            context=context,
            ref_id=ref.id,
        )

    def get(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        view: str | None = None,
        q: str | None = None,
        args: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Response:
        # find-in-ref (gr486840): ``q`` on a concrete get is the shared
        # find; ``id=None`` keeps its older meaning below (delegate to
        # ``search``). Eye views keep their own ``q`` (ring expansion).
        if (
            isinstance(id, str)
            and id.endswith("/lookup")
            and detect_identifier_scheme(id) is None
        ):
            id = id.removesuffix("/lookup")
            view = "lookup"
        if view == "lookup":
            if id is None or q is not None:
                raise BadInput(
                    "lookup requires id and does not accept q",
                    next='get {"path": "paper/get", "id": "<DOI or handle>", "view": "lookup"}',
                )
            if isinstance(id, list):
                return self._get_batch(id, view=view, args=args)
            try:
                _, slug, _, _, _ = self._resolve_batch_element(id)
                ref = resolve_live_slug_ref(
                    self.store,
                    kind=self.spec.kind,
                    id=slug,
                    next_hint='search {"t": "paper", "q": "<title>"}',
                )
            except NotFound:
                return Response(
                    body=f"{id}: not held (no ingest queued)", result_count=0
                )
            return Response(
                body=f"{id}: held — pa{ref.id} — {ref.title} (may be a stub)",
                result_count=1,
            )
        if q is not None and not is_eye_view(view):
            return self.find_in_ref(
                id=id, view=view, q=q, queue=(args or {}).get("queue")
            )
        # Round-2 picky 2026-05-30: ``get(kind='paper', q='...')`` was
        # silently dropping ``q=`` and rendering the paper list,
        # leaving callers confused why their search returned no
        # chunks. Delegate to ``search`` when ``q=`` is present and
        # no concrete ``id=`` was given — same UX shift as the skill
        # handler's empty-q path, in the opposite direction.
        if id is None and q is not None and q.strip():
            return self.search(q=q)
        if id is None:
            return self._render_list_papers()
        if isinstance(id, list):
            return self._get_batch(id, view=view, args=args)
        if (
            self.spec.kind == "paper"
            and _normalise_view(view) == "status"
            and detect_identifier_scheme(str(id).strip().partition("~")[0]) == "doi"
        ):
            # Check availability before the DOI miss can request acquisition.
            return self._fetch_status_view([str(id)])
        id = self._rewrite_chunk_handle(id)
        # gr819220: a viewless DOI get queues the bounded ingest itself
        # (gr551840 restored) — the opt-in spelling kept agents on a
        # retry loop the error named but they never followed. A named
        # view stays a read: its miss answers "not held" with the
        # acquisition doors, and a non-paper kind keeps the NotFound.
        queues = view is None and self.spec.kind == "paper"
        try:
            raw_id = _maybe_resolve_doi(self.store, str(id), kind=self.spec.kind)
        except NotFound:
            queued = _queue_doi_ingest(
                self.store, str(id), queue=queues, explicit=_queue_explicit(args)
            )
            if queued is not None:
                return queued
            not_held = _viewed_doi_not_held(str(id), view=view, kind=self.spec.kind)
            if not_held is not None:
                return not_held
            raise
        kind = self.spec.kind
        slug, chunk_spec, path_view, s_window = _parse_paper_id(raw_id, kind)

        if chunk_spec is None and _normalise_view(path_view or view) == "retired":
            # Opt-in tombstone read (gr548660): resolve the row WITHOUT
            # the liveness filter — a merged loser's slug redirects to
            # the survivor, so only ``pa<id>``/digits address it.
            tomb = self._resolve_ref_incl_retired(slug)
            if tomb is None:
                raise NotFound(
                    f"{kind} id={id!r} resolves to no ref (live or retired)",
                    next=f"{render_verb('search', kind, q='...')} to find the ref",
                )
            from precis.handlers._retired_view import render_retired_ref

            return render_retired_ref(self.store, tomb)

        ref = resolve_live_slug_ref(
            self.store,
            kind=kind,
            id=slug,
            next_hint=f"{render_verb('search', kind, q='your query')} to find existing",
            # Lazy (gr674691): the suggestion scan only matters when the
            # slug misses — on a hit it was a full-corpus fetch thrown
            # away, once per element under ``id=[...]``.
            options=lambda: _suggest_paper_slugs(slug, store=self.store, kind=kind),
        )

        # Citation-chunk-grounding "active paper" trigger (see
        # workers/inbound_chase.py): the first
        # time a paper is actually read — any view, any chunk range —
        # flags it for the inbound-citer sweep, once, permanently. Dark
        # behind the ``inbound_chase.enabled`` setting (no-op check + no
        # tag write while off); no-op on every later read once tagged.
        from precis.workers.inbound_chase import mark_paper_active

        mark_paper_active(self.store, ref)

        # cite_resolve access mark (gr513768 slice 5): same read event,
        # marks CITERES:pending once — the only thing the dark pass's
        # claim query reads. Dark behind PRECIS_CITE_RESOLVE_ENABLED.
        from precis.workers.cite_resolve import mark_paper_for_cite_resolve

        mark_paper_for_cite_resolve(self.store, ref)

        # Path view (`slug/cite/bib`) takes precedence over kwarg `view`,
        # because the agent is being explicit in the id. Whatever wins,
        # normalise it through the same alias map so view='cite/bib' and
        # view='bibtex' resolve identically — the MCP critic flagged the
        # asymmetry where the path form accepted 'cite/bib' but the kwarg
        # form rejected it.
        effective_view = _normalise_view(path_view or view)
        # Phase F 2026-05-31: validate against per-kind enum so the
        # agent gets the accepted list back in one round-trip on a
        # bogus or missing-arg view. ``None`` (no view requested)
        # always passes through to the overview / chunk-resolver
        # paths below.
        if effective_view is not None:
            accepted = self.accepted_views(id=ref)
            if effective_view not in accepted:
                # Figure family: ``view='figures'`` serves the
                # figure-caption index (td733057); 'fig'/'figure' are
                # the singular aliases agents guess at, and ``fig/<N>``
                # is the reserved affordance the help skill advertises.
                # Name the working caption index rather than letting
                # either shape fall into the raw enum error below.
                if effective_view in ("fig", "figure"):
                    from precis.errors import Unsupported

                    raise Unsupported(
                        f"figure view {effective_view!r} not implemented "
                        f"for the paper kind",
                        options=accepted,
                        next=(
                            "use view='figures' for the figure-caption "
                            "index (one row per figure with its pc and "
                            "~ord handles). Figure binaries aren't "
                            "served - read the caption chunk by handle. "
                            "See the 'Figures' section of "
                            "precis-paper-help."
                        ),
                    )
                if effective_view.startswith("fig/"):
                    from precis.errors import Unsupported

                    raise Unsupported(
                        f"paper view {effective_view!r} is a reserved "
                        f"affordance — fig/<N> is not served and "
                        f"the build does not implement it",
                        next=(
                            "until figure-binary serving is wired, use "
                            "view='figures' for the caption index and "
                            "read the caption chunk by its pc handle; "
                            "see precis-paper-help"
                        ),
                    )
                from precis.errors import Unsupported

                raise Unsupported(
                    f"unknown view {effective_view!r} for kind={kind!r}",
                    options=accepted,
                    next=(
                        f"view= for kind={kind!r} accepts: {accepted}; "
                        f"omit view= for the {kind} overview"
                    ),
                )

        # ``args={'table'|'match'|'after_ord'}`` belong to view='tables' — anywhere
        # else (another view, a chunk range, the bare overview) they'd
        # be silently dropped; refuse and name the view they need.
        if (
            effective_view != "tables"
            and isinstance(args, dict)
            and any(
                args.get(key) is not None
                for key in ("table", "match", "after_ord", "reading")
            )
        ):
            raise BadInput(
                "args={'table'|'match'|'after_ord'|'reading'} only apply to view='tables', "
                f"not view={effective_view!r}",
                next=(
                    f"{render_verb('get', None, id=_pa(ref), view='tables', table=1)} "
                    f"or {render_verb('get', None, id=_pa(ref), view='tables', match='word')}"
                ),
            )

        # Same rule for the note selectors — ``args={'comment'|'comments'}``
        # belong to view='comments' (gr521094).
        if (
            effective_view != "comments"
            and isinstance(args, dict)
            and (args.get("comment") is not None or args.get("comments") is not None)
        ):
            raise BadInput(
                "args={'comment'|'comments'} only apply to view='comments', "
                f"not view={effective_view!r}",
                next=(
                    f"{render_verb('get', None, id=str(_pa(ref)), view='comments', comments=5)}"
                ),
            )

        # Combined form: ``slug~A..B/<view>`` → a range-scoped read.
        # ``toc``, ``sentences`` and ``summaries`` are the range-capable
        # views — the ones with a sensible "this range only" meaning;
        # anything else with a chunk_spec is refused below.
        if chunk_spec is not None and effective_view is not None:
            if effective_view == "summaries":
                return self._render_summaries(ref, scope=chunk_spec)
            if effective_view == "toc":
                return self._render_toc(ref, scope=chunk_spec)
            if effective_view == "sentences":
                # gr716229: the numbered-sentence read IS the chunk-scoped
                # view — its whole purpose is numbering one block's
                # sentences so a measure span like 's3' can be checked
                # against the exact text it names before writing (the
                # gr725288 "split this range" read is the same view). A
                # trailing ``/sA..B`` window resumes the read inside one
                # oversized chunk (the renderer's budget cut emits it).
                return self._render_sentences_view(ref, chunk_spec, s_window)
            # Build the full id string first, then repr() it whole — the
            # MCP critic flagged ``id={slug!r}~{lo}..{hi}/toc`` as
            # producing ``id='slug'~38..38/toc`` (slug repr'd, suffix
            # outside the quotes) which is a SyntaxError when pasted.
            recovery_id = f"{_pa(ref)}~{chunk_spec[0]}..{chunk_spec[1]}/toc"
            raise BadInput(
                f"cannot combine chunk selector (~N..M) with view={effective_view!r}",
                # The caller almost always wants the ref-level view (a
                # ``pc<id>`` chunk handle from search results + view=
                # lands here — gr484234-era mining). Name that call, then
                # the range-scoped form that does exist.
                next=(
                    f"the view is ref-level — drop the selector: "
                    f"{render_verb('get', None, id=str(_pa(ref)), view=effective_view)}; "
                    f"or keep the range with view='toc', 'sentences' or 'summaries': "
                    f"{render_verb('get', None, id=str(recovery_id))}"
                ),
            )

        if chunk_spec is not None:
            return self._render_chunks(ref, chunk_spec)

        if effective_view is None:
            if kind == "paper":
                from precis.store.si_links import queue_si_on_attention

                queue_si_on_attention(self.store, ref.id, "mcp_get")
            return self._render_overview(ref)

        return self._render_view(ref, effective_view, args=args)

    # -- batch get (``id=[...]``, gr501175) -----------------------------------

    def _get_batch(
        self,
        ids: list[Any],
        *,
        view: str | None = None,
        args: dict[str, Any] | None = None,
    ) -> Response:
        """``get(id=[...])``: one summary block per id, gripe-style
        (``_numeric_ref._get_batch``).

        Elements take every address the single ``get`` does — slug,
        ``pa<id>`` record handle, bare ref_id, DOI/arXiv, a ``pc<id>``
        chunk handle, or an id carrying its own ``~N``/``/view``
        selector (that element renders the single-id shape, so a list
        of ``pc`` handles reads several chunks at once). The default
        renders a compact block — handle, title, byline/venue, block
        count — not the full overview, for the same reason the
        numeric-ref batch is summary-shaped; ``view=`` maps the
        single-id view over the list, and ``view='status'`` delegates
        to the search-side status table (``search(view='status',
        ids=[…])``, gr500651) — "state of these N ids" is the same
        question asked on the other verb. A missing or deleted element
        is a one-line block, not a failed call.

        gr575784/gr575843: a batch of unheld DOIs (a pasted bibliography)
        hit the per-call mint cap (:data:`_BATCH_DOI_QUEUE_CAP`) one
        silent "cap reached" at a time, leaving the caller to loop
        ``put`` for every DOI past the 5th. A pre-scan now counts how
        many elements would actually mint before touching any of
        them; past the cap it asks for ``args={'confirm_bulk': True}``
        up front instead, so a legitimate large batch goes through in
        one call. The pre-scan runs only for a caller that may
        ``put(kind='paper')`` (:func:`_paper_write_permitted`): the
        resubmit it names mints nothing for a read-capability token —
        ``_queue_doi_ingest`` refuses each element on the same probe —
        so such a batch renders the plain per-element misses
        (gr790191 review).

        A batch carrying a view is a read (gr715493): it skips the
        ``confirm_bulk`` pre-scan and never queues, so each unheld DOI
        reads as its not-held line with the acquisition doors.
        """
        kind = self.spec.kind
        if not ids:
            raise BadInput(
                "id=[] is empty",
                next=f"{render_verb('get', kind, id=['<handle-or-slug>'])}",
            )
        if len(ids) > _BATCH_ID_CAP:
            from precis.handlers._numeric_ref import _id_batch_next

            raise BadInput(
                f"id=[...] takes at most {_BATCH_ID_CAP} ids, got {len(ids)}",
                next=_id_batch_next("get", kind, ids),
            )
        if view == "lookup":
            results = [self.get(id=elem, view="lookup") for elem in ids]
            return Response(
                body="\n\n".join(result.body for result in results),
                result_count=sum(result.result_count or 0 for result in results),
            )
        if str(view or "").strip() == "status":
            # ``search(kind='paper', view='status', ids=[…])`` is the
            # same table — the caller already had the list, just on the
            # other verb (the gr501175 arg sample).
            return self._fetch_status_view([str(i) for i in ids])
        confirm_bulk = bool((args or {}).get("confirm_bulk"))
        explicit = _queue_explicit(args)
        queues = view is None and kind == "paper"
        if not confirm_bulk and queues and _paper_write_permitted():
            pending = 0
            for elem in ids:
                try:
                    self._resolve_batch_element(elem)
                except NotFound:
                    doi = _queueable_doi(str(elem).strip())
                    if (
                        doi is not None
                        and _retired_paper_id_for_doi(self.store, doi) is None
                    ):
                        pending += 1
                except Gone:
                    pass
            if pending > _BATCH_DOI_QUEUE_CAP:
                resubmit: dict[str, str | bool] = {"confirm_bulk": True}
                if explicit:
                    resubmit["queue"] = "explicit"
                return Response(
                    body=(
                        f"{pending} of {len(ids)} ids are unheld DOIs that "
                        "would each queue a new ingest job — over the "
                        f"per-call cap ({_BATCH_DOI_QUEUE_CAP}); resubmit "
                        f"with args={resubmit!r} to queue all "
                        f"{pending} in this one call"
                    )
                )
        blocks: list[Response] = []
        queue_budget = [len(ids) if confirm_bulk else _BATCH_DOI_QUEUE_CAP]
        for elem in ids:
            shown = str(elem)
            try:
                raw, slug, chunk_spec, path_view, _s_win = self._resolve_batch_element(
                    elem
                )
                if view is not None or chunk_spec is not None or path_view is not None:
                    blocks.append(self.get(id=raw, view=view))
                    continue
                ref = resolve_live_slug_ref(
                    self.store,
                    kind=kind,
                    id=slug,
                    next_hint=f"{render_verb('search', kind, q='...')} to find existing",
                )
                blocks.append(Response(body=self._batch_summary(ref)))
            except NotFound:
                queued = _queue_doi_ingest(
                    self.store,
                    shown,
                    budget=queue_budget,
                    queue=queues,
                    explicit=explicit,
                )
                blocks.append(
                    queued
                    if queued is not None
                    else Response(body=_batch_paper_miss(shown, kind=kind))
                )
            except Gone:
                blocks.append(Response(body=f"{shown}  deleted"))
        header = f"# {len(ids)} {kind}s (batch)\n\n"
        # A DOI navigation link must stay a read even if the paper is unheld.
        first_view = (
            {"view": "full"}
            if kind == "paper" and _queueable_doi(str(ids[0]).strip())
            else {}
        )
        trailer = render_next_section(
            [
                (
                    f"{render_verb('get', kind, id=ids[0], **first_view)}",
                    f"read the first {kind} in full",
                ),
                (
                    f"{render_verb('search', kind, view='status', ids=[])}",
                    "per-paper ingest/fetch state",
                ),
            ]
        )
        body = header + "\n\n".join(block.body for block in blocks) + trailer
        if not any(block.budget_fit is not None for block in blocks):
            return Response(body=body, result_count=len(ids))

        def fit(cap: int) -> str:
            # Keep each child's continuation intact. The batch heading and
            # separators are mandatory; individual reads retain navigation.
            available = cap - body_bytes(header) - 2 * (len(blocks) - 1)
            available -= sum(body_bytes(b.body) for b in blocks if b.budget_fit is None)
            structured = [b for b in blocks if b.budget_fit is not None]
            # Small children use only their actual size, leaving the rest to
            # the larger ones irrespective of their position in the batch.
            pages: dict[int, str] = {}
            try:
                for remaining, block in enumerate(
                    sorted(structured, key=lambda b: body_bytes(b.body))
                ):
                    budget = available // (len(structured) - remaining)
                    assert block.budget_fit is not None
                    page = block.budget_fit(budget)
                    pages[id(block)] = page
                    available -= body_bytes(page)
            except ResultBudgetExceeded as exc:
                raise ResultBudgetExceeded(
                    "the batch budget cannot fit a sentence page for every item",
                    next="read the batch items individually with the same selectors",
                ) from exc
            return header + "\n\n".join(pages.get(id(b), b.body) for b in blocks)

        return Response(body=body, result_count=len(ids), budget_fit=fit)

    def _rewrite_chunk_handle(self, raw: str | int) -> str | int:
        """A bare ``pc<id>`` chunk handle → ``<slug>~<ord>``.

        Dispatch rewrites a chunk handle before the handler sees it
        (``_maybe_infer_kind_from_handle``); a direct ``get(id='pc…')``
        on the handler must read the same chunk, as the batch path
        already does in :meth:`_resolve_batch_element`. A trailing view
        path (``pc512/sentences``) reattaches to the rewritten selector
        — the same selector the slug form takes. Anything that is not
        a live paper chunk handle comes back unchanged.
        """
        # A ``~`` selector (table row/col) is not a bare handle — leave it.
        if not isinstance(raw, str) or "~" in raw:
            return raw
        mm = re.match(r"^([a-zA-Z]{2}\d+)(/.*)$", raw.strip())
        base, suffix = (mm.group(1), mm.group(2)) if mm else (raw, "")
        normalized = handle_registry.normalize(base)
        if not handle_registry.is_well_formed(normalized):
            return raw
        resolved = self.store.resolve_handle(normalized)
        if (
            resolved is None
            or resolved.kind != self.spec.kind
            or resolved.chunk_id is None
            or resolved.chunk_ord is None
        ):
            return raw
        return f"{resolved.public_id}~{resolved.chunk_ord}{suffix}"

    def _resolve_batch_element(
        self, elem: Any
    ) -> tuple[
        str, str, tuple[int, int] | None, str | None, tuple[int, int | None] | None
    ]:
        """One ``id=[...]`` element → ``(raw, slug, chunk_spec, path_view, s_window)``.

        Universal handles self-identify: a ``pa<id>`` record handle
        rewrites to the slug, a ``pc<id>`` chunk handle to
        ``<slug>~<ord>`` — the same rewrite dispatch's single-id path
        does (``_maybe_infer_kind_from_handle``) — so a batch of ``pc``
        handles reads chunks, and a handle of another kind refuses
        naming the right one. ``raw`` is the re-parsable id string
        (selectors preserved) for the full-render path; ``slug`` is
        the bare ref address for the summary path.
        """
        kind = self.spec.kind
        raw = str(elem).strip()
        mm = re.match(r"^([a-zA-Z]{2}\d+)([~/].*)$", raw)
        base, suffix = (mm.group(1), mm.group(2)) if mm else (raw, "")
        normalized = handle_registry.normalize(base)
        if handle_registry.is_well_formed(normalized):
            resolved = self.store.resolve_handle(normalized)
            if resolved is not None:
                if resolved.kind != kind:
                    raise BadInput(
                        f"id element {raw!r} is a {resolved.kind} handle, not {kind}",
                        next=f"{render_verb('get', resolved.kind, id=raw)}",
                    )
                if resolved.chunk_id is not None:
                    if resolved.chunk_ord is not None:
                        raw = f"{resolved.public_id}~{resolved.chunk_ord}"
                        if suffix.startswith("/"):
                            # A view path on a chunk handle
                            # (``pc512/sentences``) is a selector the
                            # single read honours too — reattach it so
                            # the batch renders the view instead of raw
                            # chunk text (gr716229 review).
                            raw += suffix
                    # ``chunk_ord=None`` falls through — the raw handle
                    # parses as a slug below and NotFound's cleanly.
                else:
                    raw = resolved.public_id + suffix
        raw = _maybe_resolve_doi(self.store, raw, kind=kind)
        slug, chunk_spec, path_view, s_window = _parse_paper_id(raw, kind)
        return raw, slug, chunk_spec, path_view, s_window

    def _batch_summary(self, ref: Ref) -> str:
        """The compact per-ref block for ``get(id=[...])``: handle +
        title line, then byline/venue and the block count."""
        meta = ref.meta or {}
        title = title_md((ref.title or "").split("\n", 1)[0].strip())
        head = f"{_pa(ref)}  {title}".rstrip()
        sub: list[str] = []
        authors = _format_authors(ref.authors)
        if authors:
            sub.append(authors)
        venue = ", ".join(
            x
            for x in (
                _clean_inline_text(str(meta.get("journal") or "")),
                str(ref.year) if ref.year else "",
            )
            if x
        )
        if venue:
            sub.append(venue)
        n_blocks = self.store.chunks.count_chunks(ref.id)
        sub.append(f"{n_blocks} block{'s' if n_blocks != 1 else ''}")
        return head + "\n" + " · ".join(sub)

    # -- search --------------------------------------------------------------

    def search(
        self,
        *,
        q: str | None = None,
        scope: str | None = None,
        tags: list[str] | None = None,
        # ``None`` picks the mode-aware default: ``_PAPER_ROWS_PAGE_SIZE``
        # rows on the default ``unique_per='paper'`` page,
        # ``_CHUNK_ROWS_PAGE_SIZE`` on the per-chunk page — the MCP
        # surface forwards ``None`` when the caller didn't name a size so
        # this default can follow the resolved row shape.
        page_size: int | None = None,
        page: int = 1,
        exclude: list[str] | None = None,
        mode: str | None = None,
        after: int | str | None = None,
        before: int | str | None = None,
        queries: list[str] | None = None,
        answers: list[str] | None = None,
        per_paper: int | None = None,
        # Row granularity: ``'paper'`` (default) collapses the fused hits
        # to one row per ref — best surviving chunk's handle + a ``more``
        # count + that chunk's keywords; ``'chunk'`` is the per-hit drill
        # shape. Omitted, ``scope=`` or ``mode='verbatim'`` imply 'chunk'
        # (both are already drill doors).
        unique_per: str | None = None,
        good: bool = False,
        title: str | None = None,
        author: str | None = None,
        # dispatch-injected (see runtime.dispatch._resolve_uncited_exclude,
        # ``search(uncited=<draft>)``): additional ref_ids to drop, already
        # resolved to a set — orthogonal to ``exclude=`` (which is a mixed
        # slug/container list resolved by ``resolve_exclude_paper_ids``).
        # Declared as an explicit kwarg (not swallowed by ``**_kw``) so the
        # filter can never be silently dropped for paper/cfp/datasheet.
        exclude_ref_ids: list[int] | None = None,
        # dispatch-injected (see runtime.dispatch._resolve_cited_include /
        # ._resolve_hubbed_facet — ``search(cited=<draft>)`` /
        # ``search(hubbed=True)``): the inclusion mirror of
        # ``exclude_ref_ids``, already resolved. ``None`` means no
        # restriction; an empty list means "restricted to zero sources"
        # and must return zero hits, not fall through unfiltered.
        include_ref_ids: list[int] | None = None,
        # dispatch-injected (runtime.dispatch — the ``q='*'`` fold
        # marker): the caller's ``q`` was an explicit match-all before
        # the dispatcher folded it to ``None``, so a bare ``queries=``
        # must not promote a leg over it — locally this is what
        # ``match_all_q`` detects for a direct ``q='*'`` call.
        _match_all_q: bool | None = None,
        # dispatch-injected (runtime.dispatch — the promotion-decision
        # marker): ``DispatchMixin._promote_paper_queries`` already took
        # or declined the bare-``queries=`` promotion for this call, so
        # the promotion sites below stand down rather than re-decide —
        # an omitted ``kind=`` that dispatch defaulted to ``paper`` must
        # keep the queryless refusal (the restriction is
        # explicit-single-paper, gr799613 review). ``None`` — a direct
        # handler call with no dispatcher — leaves the local decision.
        _paper_queries_decided: bool | None = None,
        # ``view='count'`` (gr500649): filtered total + ``group_by=``
        # facets, same contract as the numeric-ref kinds. The count
        # composes the ref-level filters (serves=/stamp=/record_type=/
        # has_fulltext=/linked_from/lacks plus ids=/exclude=/after=/
        # before=) and refuses the hit-shape args it can't express —
        # nothing drops silently (gr605583). ``view='status'``
        # (gr500651, ``ids=`` handles/slugs) and ``view='ingest'``
        # (gr500643, ``days=``) are paper-only ingest-state reads.
        view: str | None = None,
        kw: str | list[str] | None = None,
        group_by: str | list[str] | None = None,
        agg: str | None = None,
        since: str | None = None,
        until: str | None = None,
        ids: list[str] | None = None,
        days: int | None = None,
        # ``args={'serves': 'quest:<id>'}`` (gr503059): restrict hits to
        # the refs serving that quest (inbound ``serves`` edges, live
        # only). ``args={'has_fulltext': True|False}`` restricts to refs
        # with / without body chunks — SQL-level, honest in paged totals.
        # ``args={'record_type': 'software'|'dataset'}`` (gr514384)
        # restricts to papers typed as whole-record cites.
        serves: str | None = None,
        has_fulltext: bool | None = None,
        record_type: str | None = None,
        # ``args={'chunk_kind': 'table'}`` (gr506762): restrict hits to
        # chunks of the named kind(s) — a table-only search for the
        # parsed-grid read. Validated against ``chunk_kinds.slug``;
        # implies the per-chunk drill shape like ``scope=``.
        chunk_kind: str | list[str] | None = None,
        # ``args={'stamp': '<meta key>'}`` (gr517627): the live refs
        # carrying that ``refs.meta`` worker/enrichment stamp —
        # ``s2_enrich_failed``, ``s2_enriched_at``, … With no
        # ``q=`` this is a paged ids+count listing (verifying a stamp
        # cohort without SQL); with ``q=`` it restricts hits via the
        # include channel like ``record_type=``.
        stamp: str | None = None,
        # ``args={'linked_from': '<kind>'}`` / ``args={'lacks': '<kind>'}``
        # (gr538073): the link-cohort filter — refs with an inbound edge
        # (any relation) from a live ref of the ``linked_from`` kind,
        # and/or with no live edge to or from a ref of the ``lacks``
        # kind. With ``linked_from`` the ``tags=`` list narrows the
        # *source* refs (``tags=['SPACE:research']`` filters the
        # memories), not the hits. No ``q=`` → a paged listing;
        # ``view='count'`` → the filtered total; with ``q=`` the cohort
        # restricts hits through the include channel like ``serves=``.
        linked_from: str | None = None,
        lacks: str | None = None,
        # ``args={'min_quartile': 'Q1'|'Q2'|'Q3'|'Q4'}`` (gr606422):
        # restrict to refs whose venue's latest Scimago SJR quartile is
        # at least that good (``'Q2'`` keeps Q1 and Q2 venues), read off
        # the ``venue_metrics`` table ``precis venue-metrics`` loads.
        # Rides the include channel like ``serves=`` — it composes into
        # the stamp/link/tags listings and the ``title=``/``author=``
        # byline lookup the same way, and alone (no ``q=``/``tags=``/
        # listing filter/byline lookup) refuses rather than silently
        # widening to the whole corpus. ``good=True`` has no venue
        # cohort — the combination refuses rather than submitting an
        # unfiltered campaign (td609081).
        min_quartile: str | None = None,
        # ``args={'unread': True|False}`` (gr653528): the read-state
        # cohort — papers with no visible ``read-paper:`` closing note
        # (``False`` keeps only the ones carrying it). Paper-only: the
        # read-paper pass doesn't run on cfp/datasheet.
        # ``args={'ingested_after'|'ingested_before': '<iso>'}`` bound
        # the *landing* stamp — first live body chunk, ``refs.created_at``
        # for card-only/chunkless (the ``view='ingest'`` definition) —
        # not ``since=``/``until=`` (ref mint) or ``after=``/``before=``
        # (publish year). With no ``q=`` a paged listing; with ``q=``
        # they restrict hits through the include channel like
        # ``serves=``; ``view='count'`` composes them.
        unread: bool | None = None,
        ingested_after: str | datetime | None = None,
        ingested_before: str | datetime | None = None,
        # ``args={'id_min': N}`` / ``args={'id_max': M}`` (gr653528 —
        # the same spell the numeric-ref kinds take, gr514477): bound
        # the ref-id range. On the no-q listing it's the keyset cursor
        # — the listing orders by ref id newest-first and its ``next:``
        # row re-issues the call with ``'id_max': <last id - 1>``, so a
        # backlog deeper than the 100-row ``page_size`` cap still walks
        # (``page=`` refuses). ``view='count'`` takes it as a SQL
        # bound; with ``q=`` it materializes into the include channel
        # like ``serves=``.
        id_min: int | str | None = None,
        id_max: int | str | None = None,
        **_kw: Any,
    ) -> Response:
        """Dispatch to the right search collaborator (see ``_paper_search.py``).

        Six shapes, checked in order: ``title=``/``author=`` (byline
        record lookup), a bare ``tags=`` with no ``q=`` (recency-ordered
        ref listing, gr311340 — see :meth:`_render_tags_only_search`),
        ``args={'unread'|'ingested_after'|'ingested_before'}`` with no
        ``q=`` (the read-state listing, gr653528 — see
        :meth:`_render_read_state_search`), ``good=True``
        (deep-search campaign submit), else the block-hit fused search
        (single-leg or broad). A bare ``queries=`` with no ``q=``
        promotes its first usable phrasing to ``q`` on ``paper``
        (gr799613 — ``q`` is leg 0 of the fused set) at two sites:
        the keyword-navigation door (``view='toc'``/``args={'kw': …}``)
        promotes ahead of its ``q`` validation, and the general site
        promotes once the doors that keep their own ``queries=``
        refusal (``view='count'``, the byline lookup) have passed —
        the cohort listing doors and the fused path then see the same
        call. A ``'*'`` entry is the match-all spelling folded to
        no-query (gr538071) — it promotes nothing and rides no leg.
        Both sites stand down when dispatch's
        ``_promote_paper_queries`` already decided (the
        ``_paper_queries_decided`` marker) — an omitted ``kind=``
        defaulted to ``paper`` keeps the queryless refusal — and for
        direct calls they decide locally. The ``cfp``/``datasheet``
        subclasses share this method
        but keep their queryless refusals — the promotion is gated on
        ``kind == 'paper'``. This method only
        validates + routes; the actual retrieval
        and rendering live in
        :mod:`precis.handlers._paper_search`.
        """
        kind = self.spec.kind
        from precis.handlers._numeric_ref import _require_count_agg_view

        _require_count_agg_view(agg, view)
        # An explicit ``q='*'`` is a caller-chosen query: it folds to
        # ``None`` but is never replaced by a promoted ``queries=`` leg.
        # ``_match_all_q`` carries the same fact through dispatch, where
        # the fold already ran before this call (gr799613 review).
        match_all_q = bool(_match_all_q) or (isinstance(q, str) and q.strip() == "*")
        # The promotion decision on a dispatched call belongs to
        # ``DispatchMixin._promote_paper_queries`` (marker carried as
        # ``_paper_queries_decided``) — an omitted ``kind=`` defaulted
        # to paper keeps the queryless refusal instead of re-deciding
        # here and ranking (gr799613 review). ``None`` = a direct call,
        # which decides locally at the two promotion sites below.
        promotion_decided = _paper_queries_decided is not None
        # mode='literal'/'verbatim' run one single-leg pass in
        # ``search_chunks_multi`` and fuse nothing — promoting a bare
        # ``queries=`` there would rank the first phrasing and silently
        # drop the rest, so both sites stand down and the queryless
        # refusal stands (gr799613 review; dispatch declines the same
        # way ahead of routing).
        mode_fuses = not (
            isinstance(mode, str) and mode.strip().lower() in ("literal", "verbatim")
        )
        q = fold_match_all_q(q)
        linked_from_kind = (
            self._link_scope_kind(linked_from, "linked_from")
            if linked_from is not None
            else None
        )
        lacks_kind = (
            self._link_scope_kind(lacks, "lacks") if lacks is not None else None
        )
        link_scope = linked_from_kind is not None or lacks_kind is not None
        # With ``linked_from`` the ``tags=`` list narrows the *source*
        # refs — ``tags=['SPACE:research']`` on the memories (gr538073) —
        # so it is consumed here and the paper-side tag filter stays off.
        from_tags = (
            Tag.normalize_filter(tags, kind=linked_from_kind)
            if tags and linked_from_kind is not None
            else None
        )
        if linked_from_kind is not None:
            tags = None
        # ``args={'stamp': …}`` normalisation is hoisted ahead of the
        # view dispatch so ``view='count'`` sees the same validated value
        # the stamp/listing doors do (gr605583).
        stamp_norm = (
            str(stamp).strip() if isinstance(stamp, str) and stamp.strip() else None
        )
        if stamp is not None and stamp_norm is None:
            raise BadInput(
                f'"stamp": "<stamp>" takes a non-empty meta key, got {stamp!r}',
                next='search {"t": "paper", "stamp": "s2_enrich_failed"}',
            )
        # ``args={'min_quartile': 'Qn'}`` — hoisted ahead of the view
        # dispatch like ``stamp_norm`` so view='count' sees the same
        # validated value the hit/listing doors do (gr606422).
        quartile_norm: str | None = None
        if min_quartile is not None:
            candidate = str(min_quartile).strip().upper()
            if candidate not in ("Q1", "Q2", "Q3", "Q4"):
                raise BadInput(
                    f"\"min_quartile\": \"<min_quartile>\" takes 'Q1'–'Q4', got {min_quartile!r}",
                    options=["Q1", "Q2", "Q3", "Q4"],
                    next=f"{render_verb('search', kind, q='…', min_quartile='Q1')}",
                )
            quartile_norm = candidate
        # ``args={'unread': …}`` / ``args={'ingested_after'|
        # 'ingested_before': …}`` (gr653528) — hoisted like ``stamp_norm``
        # so ``view='count'``, the listing door and the q= include channel
        # all see the same validated values.
        if unread is not None:
            if not isinstance(unread, bool):
                raise BadInput(
                    f'"unread": "<unread>" takes a boolean, got {unread!r}',
                    next='search {"t": "paper", "unread": "<true>"}',
                )
            if kind != "paper":
                raise BadInput(
                    f'"unread": "<unread>" is paper-only (kind={kind!r}) — '
                    "the read-paper pass leaves notes only on papers",
                    next='drop "unread": "<unread>"',
                )
        from precis.handlers._numeric_ref import _parse_id_range, _parse_window_bound

        ingested_after_dt = _parse_window_bound(ingested_after, "ingested_after")
        ingested_before_dt = _parse_window_bound(ingested_before, "ingested_before")
        # ``args={'id_min'/'id_max'}`` — the ref-id bounds, validated
        # once up front like the window bounds so every door below
        # composes or refuses rather than silently dropping.
        id_lo, id_hi = _parse_id_range(id_min, id_max, kind=kind)
        if (
            ingested_after_dt is not None
            and ingested_before_dt is not None
            and ingested_after_dt >= ingested_before_dt
        ):
            raise BadInput(
                f"ingested_after={ingested_after!r} is not before "
                f"ingested_before={ingested_before!r}",
                next='"ingested_after": "2026-11-01", "ingested_before": "2026-11-13"',
            )
        read_state = (
            unread is not None
            or ingested_after_dt is not None
            or ingested_before_dt is not None
        )
        # Broad-retrieval leg cap, checked on the caller's list: the
        # same bound + message as the MCP tool surface
        # (``tools/core.py``), re-enforced here because the agentic
        # tier calls the handler directly. It must run ahead of BOTH
        # ``queries=``→``q`` promotion sites — the keyword-navigation
        # door just below and the general one after the byline door —
        # because once the first phrasing promotes, ``queries`` is one
        # leg shorter and a nine-entry call would slip the bound
        # (gr799613 review). ``answers=`` keeps its check with the
        # fused path below — it never promotes.
        if queries is not None and len(queries) > _BROAD_LEG_CAP:
            raise BadInput(
                f"queries= has {len(queries)} entries, max {_BROAD_LEG_CAP}",
                next="pass up to 8 distinct rephrasings; merge the rest",
            )
        if kw is not None and view not in (None, "toc"):
            raise BadInput(
                "kw= filters the ranked paper pool, not this view",
                next='search {"t": "paper", "q": "catalysis", "view": "toc", "kw": "solar"}',
            )
        if view == "toc" or kw is not None:
            # Keyword navigation pools the same fused ranked set the
            # broad path produces, so a bare ``queries=`` promotes its
            # first phrasing to the ``q`` leg here too (gr799613
            # review: validating ``q`` ahead of the promotion left
            # ``view='toc'``/``args={'kw': …}`` as the one ranked door
            # still refusing ``queries=`` alone, which
            # precis-search-help advertises as a valid broad search).
            # Gated on paper like the main promotion — ``kw`` reaches
            # this door on a subclassed kind, which keeps its
            # queryless refusal via validate_navigation — and standing
            # down when dispatch already decided (a dispatched call
            # arrives with ``q`` promoted or its shape declined) or
            # when the call is a good=True campaign submit, which is
            # not a ranked search and keeps its own q= requirement
            # (gr799613 review).
            if (
                kind == "paper"
                and not good
                and not match_all_q
                and not promotion_decided
                and mode_fuses
            ):
                q, queries = _promote_first_query_leg(q, queries)
            from precis.handlers._paper_search_toc import validate_navigation

            validate_navigation(
                kind=kind, q=q, kw=kw, good=good, title=title, author=author
            )
        if view is not None and view not in ("index", "ids", "toc"):
            if view == "count":
                # The count's filtered set composes the ref-level
                # filters the listing paths honour (gr605583 — an arg
                # the view can't express refuses, it never silently
                # drops): ``serves=``/``stamp=``/``ids=`` intersect the
                # include channel the same way the q= path composes
                # them, ``record_type=`` is the ``meta_eq`` filter,
                # ``has_fulltext=`` is the same body predicate the
                # fused legs apply, and ``exclude=``/``after=``/
                # ``before=`` resolve like the browse listings. What
                # remains — hit-shape args and other views' knobs —
                # refuses first so no key is silently dropped.
                unapplied: list[str] = []
                for label, value in (
                    ("title=", title),
                    ("author=", author),
                    ("scope=", scope),
                    ("mode=", mode),
                    ("queries=", queries),
                    ("answers=", answers),
                    ("per_paper=", per_paper),
                    ("unique_per=", unique_per),
                    ("good=", good or None),
                    ("days=", days),
                    ("page=", page if page != 1 else None),
                    ("page_size=", page_size),
                    ("args['chunk_kind']", chunk_kind),
                ):
                    if value is not None and value != [] and value != "":
                        unapplied.append(label)
                unapplied.extend(
                    sorted(
                        f"args[{k!r}]"
                        for k, v in _kw.items()
                        if v is not None and not str(k).startswith("__")
                    )
                )
                if unapplied:
                    hints: list[str] = [
                        f"{render_verb('search', kind, view='count', q='<q>')} — "
                        "selectors: tags=[…], since=…, until=…, after=…, before=…, "
                        "ids=[…], group_by=…, serves='quest:<id>', record_type='dataset', "
                        "stamp='<meta key>', has_fulltext=true, linked_from='<kind>' "
                        "or lacks='<kind>'"
                    ]
                    if days is not None:
                        hints.append(
                            "days= is the view='ingest' spell: "
                            f"{render_verb('search', kind, view='ingest', days=14)}"
                        )
                    if title or author:
                        hints.append(
                            "title=/author= is the byline record lookup — "
                            "drop view='count'"
                        )
                    raise BadInput(
                        f"{unapplied!r} "
                        f"{'is' if len(unapplied) == 1 else 'are'} not "
                        f"applied by view='count' on {kind} search — "
                        "silently dropping "
                        f"{'it' if len(unapplied) == 1 else 'them'} would "
                        "return a result the call didn't ask for",
                        next=hints,
                    )
                bf = self._resolve_browse_filters(
                    include_ref_ids=include_ref_ids,
                    exclude_ref_ids=exclude_ref_ids,
                    exclude=exclude,
                    after=after,
                    before=before,
                    since=since,
                    until=until,
                )
                include_ref_ids = bf["include_ref_ids"]
                extra_filters: list[str] = []
                if serves is not None:
                    serving = self._resolve_serves_scope(serves)
                    include_ref_ids = sorted(
                        (set(include_ref_ids) & serving)
                        if include_ref_ids is not None
                        else serving
                    )
                    extra_filters.append(f"serves={serves!r}")
                if stamp_norm is not None:
                    stamped = self._resolve_stamp_scope(stamp_norm)
                    include_ref_ids = sorted(
                        (set(include_ref_ids) & stamped)
                        if include_ref_ids is not None
                        else stamped
                    )
                    extra_filters.append(f"stamp={stamp_norm!r}")
                if ids:
                    wanted = resolve_exclude_paper_ids(
                        [str(i) for i in ids], store=self.store, kind=kind
                    )
                    include_ref_ids = sorted(
                        (set(include_ref_ids) & set(wanted))
                        if include_ref_ids is not None
                        else wanted
                    )
                    extra_filters.append(f"ids ({len(wanted)} resolved)")
                if quartile_norm is not None:
                    quartiled = self._resolve_quartile_scope(quartile_norm)
                    include_ref_ids = sorted(
                        (set(include_ref_ids) & quartiled)
                        if include_ref_ids is not None
                        else quartiled
                    )
                    extra_filters.append(f"min_quartile={quartile_norm!r}")
                meta_eq: tuple[str, str] | None = None
                if record_type is not None:
                    rt = str(record_type).strip().lower()
                    if rt not in RECORD_TYPES:
                        raise BadInput(
                            f"record_type= takes 'software' or 'dataset', "
                            f"got {record_type!r}",
                            options=sorted(RECORD_TYPES),
                            next=f"{render_verb('search', kind, record_type='software')}",
                        )
                    meta_eq = ("record_type", rt)
                if has_fulltext is not None and not isinstance(has_fulltext, bool):
                    raise BadInput(
                        f"has_fulltext must be a boolean, got {has_fulltext!r}",
                        next='"has_fulltext": true keeps only refs with body chunks',
                    )
                if has_fulltext is not None:
                    extra_filters.append(f"has_fulltext={has_fulltext}")
                if unread is not None:
                    extra_filters.append("unread" if unread else "read")
                if ingested_after_dt is not None or ingested_before_dt is not None:
                    ilo = _iso_z(ingested_after_dt) if ingested_after_dt else "…"
                    ihi = _iso_z(ingested_before_dt) if ingested_before_dt else "…"
                    extra_filters.append(f"ingested [{ilo}, {ihi})")
                return self._count_view(
                    q=q,
                    tags=tags,
                    group_by=group_by,
                    agg=agg,
                    since=bf["since"],
                    until=bf["until"],
                    year_from=bf["year_from"],
                    year_to=bf["year_to"],
                    meta_eq=meta_eq,
                    has_body=has_fulltext,
                    extra_filters=extra_filters,
                    exclude_ref_ids=bf["exclude_ref_ids"],
                    include_ref_ids=include_ref_ids,
                    linked_from_kind=linked_from_kind,
                    linked_from_tags=from_tags,
                    lacks_kind=lacks_kind,
                    unread=unread,
                    ingested_after=ingested_after_dt,
                    ingested_before=ingested_before_dt,
                    id_min=id_lo,
                    id_max=id_hi,
                )
            view_dropped: list[str] = []
            if read_state:
                view_dropped.append("'unread'/'ingested_after'/'ingested_before'")
            if id_lo is not None or id_hi is not None:
                view_dropped.append("'id_min'/'id_max'")
            if (isinstance(title, str) and title.strip()) or (
                isinstance(author, str) and author.strip()
            ):
                view_dropped.append("title=/author=")
            if view_dropped:
                # The remaining views render a fixed set (status/ingest)
                # these args can't express — refuse like view='count'
                # does for hit-shape args rather than drop them
                # (gr653528 review: unread/ingest bounds used to ride
                # through view='status'/'ingest' silently).
                raise BadInput(
                    f"{', '.join(view_dropped)} can't filter view={view!r} "
                    f"on {kind} search — the count view and the no-q "
                    "listing apply the cohort/range, the byline lookup "
                    "takes title=/author=",
                    next=(
                        f"{render_verb('search', kind, unread='<true>')} · "
                        f"{render_verb('search', kind, view='count', unread='<true>')}"
                    ),
                )
            if view in ("status", "ingest"):
                refuse_diagnostic_queries(view, queries)
                if view == "status":
                    return self._fetch_status_view(ids)
                return self._ingest_rate_view(days)
            # Only name views the kind actually serves (gr520077): the
            # chase queue is the DOI-fetcher backlog — paper-only.
            options = ["count", "status", "ingest", "stubs"] + (
                ["chase-queue", "toc"] if kind == "paper" else []
            )
            raise BadInput(
                f"unknown view {view!r} for {render_verb('search', kind)}",
                options=options,
                next=(
                    f"{render_verb('search', kind, view='count', group_by='tag:studytype')}"
                    " · view='status' "
                    "(ids=[…]) · view='ingest' (days=14)"
                ),
            )
        # Field-scoped byline lookup — ``title=`` / ``author=`` return
        # paper *records* (handle + citation), the targeted alternative to
        # the block-hit path when you know the title or an author. Routed
        # first: it needs no q=. Every *ref-level* filter composes the
        # same way it does on the listings — the dispatch-resolved
        # include/exclude cohorts (``cited=``/``uncited=``/``hubbed=``),
        # ``unread``/``ingested_*``, the id bounds, ``min_quartile``,
        # ``tags=``, ``serves=``, ``stamp=``, ``linked_from``/``lacks``,
        # ``has_fulltext``, ``record_type``, ``ids=``, ``exclude=`` and
        # the year/created windows all describe a refs cohort, so they
        # fold into one ``filtered_ref_clauses`` materialization
        # (gr653528 review: only ``min_quartile`` used to reach the
        # lookup; the rest — and the see-more continuation — dropped
        # silently, returning out-of-cohort papers). Hit-shape args the
        # record listing can't express refuse instead of dropping.
        title_q = title.strip() if isinstance(title, str) and title.strip() else None
        author_q = (
            author.strip() if isinstance(author, str) and author.strip() else None
        )
        if title_q or author_q:
            if kind != "paper":
                raise BadInput(
                    f"title=/author= lookup is paper-only (kind={kind!r})",
                    next='search {"t": "paper", "title": "…"}  # or author=\'…\'',
                )
            if title_q and author_q:
                raise BadInput(
                    "pass title= or author=, not both",
                    next='search {"t": "paper", "author": "Vaswani"}',
                )
            q_byline = title_q or author_q
            assert q_byline is not None  # exactly one is set (guarded above)
            unapplied_bl: list[str] = []
            for label, value in (
                ("q=", q if (isinstance(q, str) and q.strip()) else None),
                ("scope=", scope),
                ("mode=", mode),
                ("queries=", queries),
                ("answers=", answers),
                ("per_paper=", per_paper),
                ("unique_per=", unique_per),
                ("good=", good or None),
                ("args['chunk_kind']", chunk_kind),
                ("args['group_by']", group_by),
                ("days=", days),
            ):
                if value is not None and value != [] and value != "":
                    unapplied_bl.append(label)
            unapplied_bl.extend(
                sorted(
                    f"args[{k!r}]"
                    for k, v in _kw.items()
                    if v is not None and not str(k).startswith("__")
                )
            )
            if unapplied_bl:
                raise BadInput(
                    f"{unapplied_bl!r} "
                    f"{'is' if len(unapplied_bl) == 1 else 'are'} not "
                    "applied by the byline lookup — it returns paper "
                    "records, not ranked hits, so silently dropping "
                    f"{'it' if len(unapplied_bl) == 1 else 'them'} would "
                    "return papers the call didn't ask for",
                    next=(
                        f"{render_verb('search', kind, q='…')} for a block-hit "
                        "search, or keep only ref-level filters "
                        "(unread/ingested_*/id_min/id_max/min_quartile/"
                        "tags/serves/stamp/linked_from/lacks/"
                        "has_fulltext/record_type/ids/exclude/after/"
                        "before/since/until)"
                    ),
                )
            meta_eq_bl: tuple[str, str] | None = None
            if record_type is not None:
                rt = str(record_type).strip().lower()
                if rt not in RECORD_TYPES:
                    raise BadInput(
                        f"record_type= takes 'software' or 'dataset', "
                        f"got {record_type!r}",
                        options=sorted(RECORD_TYPES),
                        next='search {"t": "paper", "record_type": "software"}',
                    )
                meta_eq_bl = ("record_type", rt)
            if has_fulltext is not None and not isinstance(has_fulltext, bool):
                raise BadInput(
                    f"has_fulltext must be a boolean, got {has_fulltext!r}",
                    next='"has_fulltext": true keeps only refs with body chunks',
                )
            bf = self._resolve_browse_filters(
                include_ref_ids=include_ref_ids,
                exclude_ref_ids=exclude_ref_ids,
                exclude=exclude,
                after=after,
                before=before,
                since=since,
                until=until,
            )
            # ``ids=`` resolves onto the include channel like the
            # listing doors — a named-set cohort, never dropped.
            if ids:
                wanted = resolve_exclude_paper_ids(
                    [str(i) for i in ids], store=self.store, kind=kind
                )
                bf["include_ref_ids"] = sorted(
                    (set(bf["include_ref_ids"]) & set(wanted))
                    if bf["include_ref_ids"] is not None
                    else wanted
                )
            byline_tags = Tag.normalize_filter(tags, kind=kind) if tags else None
            # The cohort materializes only when a filter exists to
            # describe it — a plain ``title=`` stays one trigram query,
            # not a corpus-wide id fetch (the ``JUNK:junk`` default
            # exclusion still applies inside the materialized cohort
            # via ``exclude_tags``, same as the listings).
            filters_active = (
                byline_tags is not None
                or link_scope
                or stamp_norm is not None
                or serves is not None
                or meta_eq_bl is not None
                or has_fulltext is not None
                or bf["include_ref_ids"] is not None
                or bool(bf["exclude_ref_ids"])
                or bf["since"] is not None
                or bf["until"] is not None
                or bf["year_from"] is not None
                or bf["year_to"] is not None
                or read_state
                or id_lo is not None
                or id_hi is not None
            )
            byline_include: list[int] | None = None
            if filters_active or quartile_norm is not None:
                cohort: set[int] | None = None
                if filters_active:
                    from precis.store._refs_ops import filtered_ref_clauses

                    clauses, params = filtered_ref_clauses(
                        kind=kind,
                        tags=byline_tags,
                        exclude_tags=_junk_exclude(tags),
                        linked_from_kind=linked_from_kind,
                        linked_from_tags=from_tags,
                        lacks_kind=lacks_kind,
                        include_ref_ids=bf["include_ref_ids"],
                        exclude_ref_ids=bf["exclude_ref_ids"],
                        since=bf["since"],
                        until=bf["until"],
                        meta_eq=meta_eq_bl,
                        has_body=has_fulltext,
                        year_from=bf["year_from"],
                        year_to=bf["year_to"],
                        unread=unread,
                        ingested_after=ingested_after_dt,
                        ingested_before=ingested_before_dt,
                        id_min=id_lo,
                        id_max=id_hi,
                    )
                    if stamp_norm is not None:
                        clauses.append("r.meta ? %s")
                        params.append(stamp_norm)
                    if serves is not None:
                        clauses.append(
                            "EXISTS (SELECT 1 FROM links l WHERE "
                            "l.dst_ref_id = %s AND l.relation = 'serves' "
                            "AND l.src_ref_id = r.ref_id)"
                        )
                        params.append(self._serves_quest_id(serves))
                    with self.store.pool.connection() as conn:
                        cohort = {
                            int(r[0])
                            for r in conn.execute(
                                "SELECT r.ref_id FROM refs r WHERE "
                                + " AND ".join(clauses),
                                params,
                            ).fetchall()
                        }
                if quartile_norm is not None:
                    quartiled = self._resolve_quartile_scope(quartile_norm)
                    cohort = (cohort & quartiled) if cohort is not None else quartiled
                byline_include = sorted(cohort) if cohort is not None else None
            # The see-more continuation re-issues every filter verbatim
            # (the read-state listing's discipline); the dispatch-
            # resolved cohorts can't respell — the note names them.
            echo_args: dict[str, Any] = {}
            if unread is not None:
                echo_args["unread"] = unread
            if ingested_after_dt is not None:
                echo_args["ingested_after"] = _iso_z(ingested_after_dt)
            if ingested_before_dt is not None:
                echo_args["ingested_before"] = _iso_z(ingested_before_dt)
            if id_lo is not None:
                echo_args["id_min"] = id_lo
            if id_hi is not None:
                echo_args["id_max"] = id_hi
            if linked_from_kind is not None:
                echo_args["linked_from"] = linked_from_kind
            if lacks_kind is not None:
                echo_args["lacks"] = lacks_kind
            if stamp_norm is not None:
                echo_args["stamp"] = stamp_norm
            if serves is not None:
                echo_args["serves"] = serves
            if has_fulltext is not None:
                echo_args["has_fulltext"] = has_fulltext
            if meta_eq_bl is not None:
                echo_args["record_type"] = meta_eq_bl[1]
            if quartile_norm is not None:
                echo_args["min_quartile"] = quartile_norm
            echo_kwargs: dict[str, Any] = {}
            # With ``linked_from`` set the caller's ``tags=`` narrowed
            # the *source* refs — it arrives here as ``from_tags`` (the
            # read-state listing's echo does the same swap), so its
            # caller spelling re-spells via :func:`tag_filter_echo`;
            # the plain tag cohort echoes the caller list verbatim.
            # Either way the continuation carries replayable spellings
            # only — the normalized ``~``/``=OPEN:`` emissions don't
            # parse back (gr802627 review).
            emit_tags = (
                [tag_filter_echo(t) for t in from_tags or []]
                if linked_from_kind is not None
                else list(tags or [])
            )
            if emit_tags:
                echo_kwargs["tags"] = emit_tags
            if ids:
                echo_kwargs["ids"] = [str(i) for i in ids]
            if exclude:
                echo_kwargs["exclude"] = [str(e) for e in exclude]
            if after is not None:
                echo_kwargs["after"] = after
            if before is not None:
                echo_kwargs["before"] = before
            if since is not None:
                echo_kwargs["since"] = since
            if until is not None:
                echo_kwargs["until"] = until
            scope_bits: list[str] = []
            if unread is not None:
                scope_bits.append("unread" if unread else "read")
            if ingested_after_dt is not None or ingested_before_dt is not None:
                ilo = _iso_z(ingested_after_dt) if ingested_after_dt else "…"
                ihi = _iso_z(ingested_before_dt) if ingested_before_dt else "…"
                scope_bits.append(f"ingested [{ilo}, {ihi})")
            if id_lo is not None or id_hi is not None:
                scope_bits.append(
                    f"id [{id_lo if id_lo is not None else '…'}, "
                    f"{id_hi if id_hi is not None else '…'}]"
                )
            if quartile_norm is not None:
                scope_bits.append(f"min_quartile={quartile_norm}")
            if byline_tags:
                scope_bits.append(f"tagged {list(tags or [])}")
            if linked_from_kind is not None:
                scope_bits.append(f"linked from {linked_from_kind}")
            if lacks_kind is not None:
                scope_bits.append(f"no {lacks_kind} link")
            if stamp_norm is not None:
                scope_bits.append(f"stamped {stamp_norm!r}")
            if serves is not None:
                scope_bits.append(f"serves {serves}")
            if has_fulltext is not None:
                scope_bits.append(f"has_fulltext={has_fulltext}")
            if meta_eq_bl is not None:
                scope_bits.append(f"record_type={meta_eq_bl[1]}")
            if include_ref_ids is not None or exclude_ref_ids:
                scope_bits.append("resolved id cohort")
            return BylineSearch(store=self.store).run(
                field="title" if title_q else "author",
                q=q_byline,
                page=page,
                # Byline pages are already one row per paper — the
                # mode-aware block-search default (25 paper rows) doesn't
                # apply here, so an unset page_size keeps the old 10.
                page_size=page_size if page_size is not None else 10,
                kind=kind,
                include_ref_ids=byline_include,
                exclude_ref_ids=bf["exclude_ref_ids"],
                min_quartile=quartile_norm,
                cohort_label=" · ".join(scope_bits) or None,
                echo_args=echo_args,
                echo_kwargs=echo_kwargs,
                scope_note=(
                    "re-add your cited=/uncited=/hubbed= scope"
                    if (include_ref_ids is not None or exclude_ref_ids)
                    else None
                ),
            )

        # A bare ``queries=`` (no ``q=``) is still the broad search —
        # ``q`` is leg 0 of the fused set, so the first usable
        # phrasing takes that slot and the rest fuse behind it
        # (gr799613: ``queries=`` is a verb-level param and the leg-cap
        # error implied the no-``q=`` form was valid, so dying on
        # "requires q=" read as a dead end). This is the general
        # promotion site — the keyword-navigation door promotes for
        # itself further up, ahead of its ``q`` validation. Here it
        # sits after the view='count' and title=/author= doors, which
        # keep their own ``queries=`` refusal (they can't express
        # fused legs at all), and before the cohort listing doors
        # (unread/id bounds/link scope/stamp/tags-only), where the
        # promoted ``q`` turns a bare ``queries=`` + cohort filter
        # into a ranked search rather than a listing. Paper-only:
        # ``cfp`` delegates its id/ingest-bound searches here and
        # ``datasheet`` inherits the method — both keep their
        # queryless ``queries=`` refusals (gr799613 review).
        # ``answers=`` alone keeps refusing — a HyDE passage is not a
        # question. (The ``queries=`` leg cap lives with the
        # navigation door's promotion site — the earlier of the two —
        # so it always sees the caller's list, not a promoted-short
        # one.) On a dispatched call the decision arrived with the
        # ``_paper_queries_decided`` marker — this site stands down so
        # an omitted ``kind=`` defaulted to paper keeps the queryless
        # refusal instead of re-deciding and ranking (gr799613 review).
        # It also stands down on ``good=True``: the async campaign
        # submit is not a ranked search (precis-search-help limits this
        # promotion to ranked search), so a bare ``queries=`` keeps the
        # campaign's own q= requirement and the call refuses below
        # exactly as it did before the promotion existed. Same on
        # ``mode='literal'``/``'verbatim'``: those exact-term modes run
        # a single-leg pass in ``search_chunks_multi`` and fuse nothing,
        # so promoting would rank the first phrasing and silently drop
        # the rest (gr799613 review).
        if (
            kind == "paper"
            and not good
            and not match_all_q
            and not promotion_decided
            and mode_fuses
        ):
            q, queries = _promote_first_query_leg(q, queries)

        # Dispatch-injected cohorts (cited=/uncited=/hubbed= → the id
        # channels) have no ``args=`` respelling — the read-state
        # listing's ``next:`` call can't carry them, so the renderer
        # flags the scope instead of silently dropping it. Captured
        # before the quartile fold, which re-issues as ``min_quartile``.
        injected_scope = include_ref_ids is not None or bool(exclude_ref_ids)
        # ``args={'ids': …}`` (gr719628) — the named-id cohort resolves
        # onto the include channel ahead of every no-q listing door: the
        # stamp and link-scope listings consume only ``include_ref_ids``,
        # so without this fold a caller's id restriction would silently
        # widen past the named cohort (r2 S2 — a queryless listing must
        # never drop a filter). The q= path rides the same channel into
        # the fused search; the read-state/tags listings fold ``ids=``
        # again inside their renderers (idempotent — same set, same
        # intersection). Captured after ``injected_scope`` so the flag
        # keeps naming only the dispatch-injected cited=/uncited=/hubbed=
        # cohorts, which have no ``args=`` respelling.
        if ids:
            wanted = resolve_exclude_paper_ids(
                [str(i) for i in ids], store=self.store, kind=kind
            )
            include_ref_ids = sorted(
                (set(include_ref_ids) & set(wanted))
                if include_ref_ids is not None
                else wanted
            )
        # ``args={'min_quartile': 'Qn'}`` (gr606422) — the venue-quartile
        # cohort intersects the include channel. Resolved here, ahead of
        # the no-q listing doors, so it composes into linked_from/lacks,
        # stamp and tags-only listings the same way ``serves=`` does.
        # Alone it refuses: a cohort filter with nothing to narrow would
        # widen silently to the whole corpus.
        if quartile_norm is not None:
            if (
                (q is None or not q.strip())
                and not tags
                and stamp_norm is None
                and not link_scope
                and not read_state
                and id_lo is None
                and id_hi is None
            ):
                raise BadInput(
                    '"min_quartile": "<min_quartile>" narrows a search — it needs '
                    "q=, tags= or a listing filter (stamp/linked_from/lacks/"
                    "unread/ingested_after/id_min)",
                    next=f"{render_verb('search', kind, q='…', min_quartile='Q1')}",
                )
            quartiled = self._resolve_quartile_scope(quartile_norm)
            include_ref_ids = sorted(
                (set(include_ref_ids) & quartiled)
                if include_ref_ids is not None
                else quartiled
            )

        # The read-state door (gr653528) precedes both: a paged listing
        # of the unread / ingest-windowed cohort that composes every
        # ref-level filter at once — ``tags=``, ``linked_from``/``lacks``,
        # ``stamp``, ``serves``, ``record_type``, ``has_fulltext``, the
        # id channels and the browse windows — so ``unread`` plus any of
        # them never silently drops a leg. With ``q=`` the same cohort
        # resolves onto the include channel further below.
        id_bounded = id_lo is not None or id_hi is not None
        if (read_state or id_bounded) and (q is None or not q.strip()):
            # Hit-shape args the listing can't express refuse rather
            # than drop silently — the ``view='count'`` discipline.
            unapplied_rs: list[str] = []
            for label, value in (
                ("scope=", scope),
                ("mode=", mode),
                ("queries=", queries),
                ("answers=", answers),
                ("per_paper=", per_paper),
                ("unique_per=", unique_per),
                ("good=", good or None),
                ("args['chunk_kind']", chunk_kind),
                ("args['group_by']", group_by),
                ("days=", days),
            ):
                if value is not None and value != [] and value != "":
                    unapplied_rs.append(label)
            unapplied_rs.extend(
                sorted(
                    f"args[{k!r}]"
                    for k, v in _kw.items()
                    if v is not None and not str(k).startswith("__")
                )
            )
            if unapplied_rs:
                raise BadInput(
                    f"{unapplied_rs!r} need a ranked search — the "
                    "unread/ingested listing has no hits to shape",
                    next=f"{render_verb('search', kind, q='…', unread='<true>')}",
                )
            return self._render_read_state_search(
                unread=unread,
                ingested_after=ingested_after_dt,
                ingested_before=ingested_before_dt,
                id_min=id_lo,
                id_max=id_hi,
                min_quartile=quartile_norm,
                injected_scope=injected_scope,
                tags=tags,
                from_tags=from_tags,
                linked_from=linked_from_kind,
                lacks=lacks_kind,
                stamp=stamp_norm,
                serves=serves,
                has_fulltext=has_fulltext,
                record_type=record_type,
                ids=ids,
                include_ref_ids=include_ref_ids,
                exclude_ref_ids=exclude_ref_ids,
                exclude=exclude,
                after=after,
                before=before,
                since=since,
                until=until,
                page=page,
                page_size=page_size if page_size is not None else 25,
            )
        # ``args={'stamp': '<meta key>'}`` (gr517627): alone, a paged
        # ids+count listing of the live refs carrying that meta stamp —
        # tags=/serves=/record_type=/has_fulltext= still narrow it (the
        # cohort filter is SQL-side, not an id-array round trip); with
        # q= it restricts hits through the same include channel
        # serves=/record_type= use.
        # The link-cohort listing (gr538073) precedes the stamp door so a
        # combined ``stamp`` + ``linked_from``/``lacks`` call composes —
        # the stamp then rides along as one more WHERE clause.
        if link_scope and (q is None or not q.strip()):
            return self._render_link_scope_search(
                linked_from=linked_from_kind,
                from_tags=from_tags,
                lacks=lacks_kind,
                stamp=stamp_norm,
                include_ref_ids=include_ref_ids,
                exclude_ref_ids=exclude_ref_ids,
                exclude=exclude,
                after=after,
                before=before,
                since=since,
                until=until,
                page=page,
                page_size=page_size if page_size is not None else 25,
            )
        if stamp_norm is not None:
            if q is None or not q.strip():
                return self._render_stamp_search(
                    stamp=stamp_norm,
                    tags=tags,
                    serves=serves,
                    has_fulltext=has_fulltext,
                    record_type=record_type,
                    include_ref_ids=include_ref_ids,
                    exclude_ref_ids=exclude_ref_ids,
                    exclude=exclude,
                    after=after,
                    before=before,
                    since=since,
                    until=until,
                    page=page,
                    page_size=page_size if page_size is not None else 25,
                )
            stamped = self._resolve_stamp_scope(stamp_norm)
            include_ref_ids = sorted(
                (set(include_ref_ids) & stamped)
                if include_ref_ids is not None
                else stamped
            )

        if q is None or not q.strip():
            # ``tags=`` alone is a valid call — precis-paper-tag-axes
            # documents ``search(kind='paper', tags=['studytype:review'])``
            # as the tag-only recipe (gr311340). Without q= there's
            # nothing to rank against, so this degrades to a filter-only
            # enumeration (recency order) rather than the FTS/semantic
            # block search below — same shape as ``_numeric_ref.py``'s
            # ``tags=``-only path. ``good=``/``queries=``/``answers=`` are
            # ranking-mode flags that need a real query; if any of those
            # are set we fall through to the original "requires q=" error
            # instead of silently ignoring them. (A ``queries=`` list
            # with a usable phrasing never reaches here — the promotion
            # above already made it the ``q`` leg.)
            if tags and not good and not queries and not answers:
                return self._render_tags_only_search(
                    tags=tags,
                    page=page,
                    page_size=page_size if page_size is not None else 10,
                    ids=ids,
                    include_ref_ids=include_ref_ids,
                    exclude_ref_ids=exclude_ref_ids,
                    exclude=exclude,
                    after=after,
                    before=before,
                    since=since,
                    until=until,
                )
            raise BadInput(
                "search requires q= or tags=",
                next=(
                    f"{render_verb('search', kind, q='your query')} or "
                    f"{render_verb('search', kind, tags=['<tag>'])}"
                ),
            )

        # Broad-retrieval boundary checks — same caps + messages as the
        # MCP tool surface (``tools/core.py``). Re-checked here because
        # the agentic tier calls the handler directly, bypassing MCP
        # validation; without this the fan-out is unbounded.
        # (``queries=``'s own cap lives further up, ahead of the
        # no-``q=`` promotion that would otherwise shorten the list
        # before this check could see it.)
        if answers is not None and len(answers) > _BROAD_LEG_CAP:
            raise BadInput(
                f"answers= has {len(answers)} entries, max {_BROAD_LEG_CAP}",
                next="pass up to 8 hypothetical-answer passages (HyDE)",
            )
        # NB ``isinstance(True, int)`` is True in Python — reject bools
        # explicitly so ``per_paper=True`` doesn't silently become cap 1.
        if per_paper is not None and (
            isinstance(per_paper, bool)
            or not isinstance(per_paper, int)
            or per_paper < 1
        ):
            raise BadInput(
                f"per_paper must be a positive integer, got {per_paper!r}",
                next="per_paper=2 keeps at most 2 hits per paper",
            )

        # ``unique_per`` — 'paper' (default) renders one row per ref on
        # the fused candidate list; 'chunk' is the per-hit drill shape.
        # The drill doors imply 'chunk': ``scope=`` already restricts to
        # one ref, and ``mode='verbatim'``'s keyword path applies no
        # per-paper collapse at all. An explicit ``unique_per='paper'``
        # with verbatim is a real conflict (the mode can't honour it), so
        # it errors rather than silently falling back to chunk rows.
        unique_per_norm = (
            str(unique_per).strip().lower() if unique_per is not None else None
        )
        if unique_per_norm is not None and unique_per_norm not in (
            "paper",
            "chunk",
        ):
            raise BadInput(
                f"unique_per must be 'paper' or 'chunk', got {unique_per!r}",
                next="unique_per='chunk' lists one row per chunk hit",
            )
        verbatim_mode = (mode or "").strip().lower() == "verbatim"
        if unique_per_norm == "paper" and verbatim_mode:
            raise BadInput(
                "unique_per='paper' does not apply to mode='verbatim' — "
                "the keyword-containment path has no ranked per-paper "
                "pool to collapse",
                next="drop mode='verbatim', or use unique_per='chunk'",
            )
        # unique_per='paper' is the *paper* shape — its headline counts
        # papers and its rows carry paper-drift semantics. Subclassed
        # kinds (cfp, datasheet) share this handler but keep chunk rows.
        if unique_per_norm == "paper" and kind != "paper":
            raise BadInput(
                f"unique_per='paper' is a paper-search shape, not kind='{kind}'",
                next="drop unique_per= — chunked hits are the shape here",
            )
        # ``args={'chunk_kind': 'table'}`` — validate against the
        # ``chunk_kinds`` catalogue; an unknown slug gets the body-kind
        # list back, like the enum on a bad ``view=``.
        chunk_kinds: list[str] | None = None
        if chunk_kind is not None:
            raw_kinds = (
                [chunk_kind] if isinstance(chunk_kind, str) else list(chunk_kind)
            )
            if not raw_kinds:
                raise BadInput(
                    '"chunk_kind": [] is empty',
                    next='"chunk_kind": "table" keeps only table chunks',
                )
            with self.store.pool.connection() as conn:
                known = {
                    str(r[0])
                    for r in conn.execute("SELECT slug FROM chunk_kinds").fetchall()
                }
            bad = [k for k in raw_kinds if str(k) not in known]
            if bad:
                raise BadInput(
                    f"unknown chunk_kind {bad[0]!r} for kind={kind!r}",
                    options=sorted(known),
                    next='"chunk_kind": "table" restricts hits to one body chunk kind',
                )
            chunk_kinds = [str(k) for k in raw_kinds]

        resolved_unique_per = (
            unique_per_norm
            if unique_per_norm is not None
            else (
                "paper"
                if kind == "paper"
                and scope is None
                and not verbatim_mode
                and chunk_kinds is None
                else "chunk"
            )
        )
        # ``per_paper=N`` is a chunk-mode diversity cap; paper rows already
        # collapse to one row per ref, so a larger cap would silently do
        # nothing. ``per_paper=1`` is exactly what paper mode applies —
        # accept it as a no-op rather than break old call sites.
        if resolved_unique_per == "paper" and per_paper is not None and per_paper != 1:
            raise BadInput(
                f"per_paper={per_paper} is a chunk-mode cap; "
                "unique_per='paper' already returns one row per paper",
                next="drop per_paper=, or pass unique_per='chunk' for the "
                "capped per-hit view",
            )
        if page_size is None:
            page_size = (
                _PAPER_ROWS_PAGE_SIZE
                if resolved_unique_per == "paper"
                else _CHUNK_ROWS_PAGE_SIZE
            )

        # ``good=True`` — the deep-search campaign surface. Does NOT
        # search inline: mints a ``good_search`` coordinator job (under
        # an auto-minted ephemeral todo) and returns an async handle
        # the caller polls. Paper-only — the cfp subclass shares this
        # method but a spec-role doc is never deep-searched.
        if good:
            if kind != "paper":
                raise BadInput(
                    f"good=True is a paper-only deep search (kind={kind!r})",
                    next='search {"t": "paper", "q": "…", "good": true}',
                )
            # The campaign has no venue cohort: submitting now would run
            # an unfiltered deep search the caller never asked for
            # (td609081 — the resolved filter used to drop silently).
            if quartile_norm is not None:
                raise BadInput(
                    "good=True mints an async deep-search campaign — "
                    '"min_quartile": "<min_quartile>" applies to the inline '
                    "search only",
                    next=f"{render_verb('search', kind, q='…', min_quartile=quartile_norm)}",
                )
            if read_state:
                raise BadInput(
                    "good=True mints an async deep-search campaign — "
                    "args={'unread'/'ingested_after'/'ingested_before'} "
                    "apply to the inline search only",
                    next=f"{render_verb('search', kind, q='…', unread=True)}",
                )
            if id_lo is not None or id_hi is not None:
                raise BadInput(
                    "good=True mints an async deep-search campaign — "
                    "args={'id_min'/'id_max'} apply to the inline "
                    "search only",
                    next=f"{render_verb('search', kind, q='…', id_min='<id_min>')}",
                )
            from precis.handlers._good_search import submit_good_search

            # self.hub is set at registration; a hand-constructed handler
            # (tests) leaves it None, so fall back to a minimal hub over
            # the same store — submit_good_search only needs hub.store
            # and hub.sibling(...).
            hub = self.hub if self.hub is not None else Hub(store=self.store)
            return submit_good_search(
                hub,
                q=q.strip(),
                queries=queries,
                answers=answers,
            )

        # ``serves='quest:<id>'`` — the refs serving that quest (its
        # inbound ``serves`` edges) intersect the include channel, same
        # composition discipline as cited=/hubbed=. An empty serving set
        # means zero hits, not an unfiltered search.
        if serves is not None:
            serving = self._resolve_serves_scope(serves)
            include_ref_ids = sorted(
                (set(include_ref_ids) & serving)
                if include_ref_ids is not None
                else serving
            )
        # ``linked_from``/``lacks`` with a q= — the link cohort intersects
        # the include channel, same composition discipline as serves=.
        if link_scope:
            scoped = self._resolve_link_scope_ids(
                linked_from=linked_from_kind,
                from_tags=from_tags,
                lacks=lacks_kind,
            )
            include_ref_ids = sorted(
                (set(include_ref_ids) & scoped)
                if include_ref_ids is not None
                else scoped
            )
        if has_fulltext is not None and not isinstance(has_fulltext, bool):
            raise BadInput(
                f"has_fulltext must be a boolean, got {has_fulltext!r}",
                next='"has_fulltext": true keeps only refs with body chunks',
            )
        if record_type is not None:
            rt = str(record_type).strip().lower()
            if rt not in RECORD_TYPES:
                raise BadInput(
                    f"record_type= takes 'software' or 'dataset', got {record_type!r}",
                    options=sorted(RECORD_TYPES),
                    next='search {"t": "paper", "q": "…", "record_type": "software"}',
                )
            # The include-channel composition, same as serves= above:
            # an empty typed set means zero hits, never unfiltered.
            typed = self._resolve_record_type_scope(rt)
            include_ref_ids = sorted(
                (set(include_ref_ids) & typed) if include_ref_ids is not None else typed
            )
        # ``unread``/``ingested_after``/``ingested_before`` with a q= —
        # the read-state cohort (gr653528) intersects the include
        # channel, same composition discipline as serves=/linked_from=:
        # an empty cohort means zero hits, not an unfiltered search.
        if read_state:
            read_cohort = self._resolve_read_state_scope(
                unread=unread,
                ingested_after=ingested_after_dt,
                ingested_before=ingested_before_dt,
                id_min=id_lo,
                id_max=id_hi,
            )
            include_ref_ids = sorted(
                (set(include_ref_ids) & read_cohort)
                if include_ref_ids is not None
                else read_cohort
            )
        elif id_lo is not None or id_hi is not None:
            # ``args={'id_min'/'id_max'}`` with a q= and no read-state
            # cohort to carry the bounds SQL-side — the range
            # materializes into the include channel like ``serves=``.
            include_ref_ids = self._include_ids_in_range(
                include_ref_ids, id_lo=id_lo, id_hi=id_hi
            )

        # The ranked path's trailer hints re-issue every ref-level
        # filter verbatim (gr653528 review — the read-state listing's
        # keyset discipline, and the byline door's echo_args echo_kwargs
        # just above): a follow-up that dropped the cohort —
        # ``unread``/ingest bounds/id bounds/``min_quartile``/tags —
        # would silently widen to papers the call never asked for
        # (read papers on an ``unread`` retro sweep). The dispatch-
        # resolved cohorts (cited=/uncited=/hubbed= → the id channels)
        # have no ``args=`` spelling; ``cohort_note`` names them
        # instead, same as the listing's injected-scope note.
        cohort_args: dict[str, Any] = {}
        if unread is not None:
            cohort_args["unread"] = unread
        if ingested_after_dt is not None:
            cohort_args["ingested_after"] = _iso_z(ingested_after_dt)
        if ingested_before_dt is not None:
            cohort_args["ingested_before"] = _iso_z(ingested_before_dt)
        if id_lo is not None:
            cohort_args["id_min"] = id_lo
        if id_hi is not None:
            cohort_args["id_max"] = id_hi
        if quartile_norm is not None:
            cohort_args["min_quartile"] = quartile_norm
        if linked_from_kind is not None:
            cohort_args["linked_from"] = linked_from_kind
        if lacks_kind is not None:
            cohort_args["lacks"] = lacks_kind
        if stamp_norm is not None:
            cohort_args["stamp"] = stamp_norm
        if serves is not None:
            cohort_args["serves"] = serves
        if has_fulltext is not None:
            cohort_args["has_fulltext"] = has_fulltext
        if record_type is not None:
            cohort_args["record_type"] = str(record_type).strip().lower()
        if chunk_kinds is not None:
            cohort_args["chunk_kind"] = list(chunk_kinds)
        cohort_kwargs: dict[str, Any] = {}
        # With ``linked_from`` set the caller's ``tags=`` narrowed the
        # *source* refs — it arrives here as ``from_tags`` and
        # re-issues under the same ``tags=`` spelling (the listing's
        # echo does the same swap), re-spelled via
        # :func:`tag_filter_echo` since the raw list was consumed;
        # the plain tag cohort echoes the caller list verbatim.
        # Either way replayable spellings only — the normalized
        # ``~``/``=OPEN:`` emissions don't parse back (gr802627
        # review).
        emit_tags = (
            [tag_filter_echo(t) for t in from_tags or []]
            if linked_from_kind is not None
            else list(tags or [])
        )
        if emit_tags:
            cohort_kwargs["tags"] = emit_tags
        if exclude:
            cohort_kwargs["exclude"] = [str(e) for e in exclude]
        if after is not None:
            cohort_kwargs["after"] = after
        if before is not None:
            cohort_kwargs["before"] = before
        cohort_note = (
            "re-add your cited=/uncited=/hubbed= scope" if injected_scope else None
        )

        # Everything else — validation, single-leg vs. broad (RRF-fused)
        # retrieval, title-match record callouts, year-omitted notice — is
        # FusedBlockSearch's job; PaperSearchResultRenderer turns the
        # result into the agent-facing Response (empty-hits DOI-aware
        # guidance, or headline + TOON table + steering trailer).
        result = FusedBlockSearch(
            store=self.store, embedder=self.embedder, kind=kind
        ).run(
            q=q,
            scope=scope,
            tags=tags,
            page_size=page_size,
            page=page,
            exclude=exclude,
            mode=mode,
            after=after,
            before=before,
            queries=queries,
            answers=answers,
            per_paper=per_paper,
            unique_per=resolved_unique_per,
            extra_exclude_ref_ids=exclude_ref_ids,
            extra_include_ref_ids=include_ref_ids,
            has_body=has_fulltext,
            chunk_kinds=chunk_kinds,
            exclude_tags=_junk_exclude(tags),
            cohort_args=cohort_args,
            cohort_kwargs=cohort_kwargs,
            cohort_note=cohort_note,
            keyword_pool=view == "toc" or kw is not None,
        )
        if view == "toc" or kw is not None:
            from precis.handlers._paper_search_toc import render_navigation

            return render_navigation(
                result, kw=kw, store=self.store, embedder=self.embedder
            )
        return PaperSearchResultRenderer(kind=kind).render(result)

    def _resolve_record_type_scope(self, record_type: str) -> set[int]:
        """``args={'record_type': 'software'}`` → the live refs of this kind
        carrying that ``meta.record_type`` (gr514384 — the whole-record
        cite discoverability filter; SQL-level, honest in paged totals via
        the ``include_ref_ids`` channel)."""
        with self.store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT ref_id FROM refs WHERE kind = %s "
                "AND retired_at IS NULL AND meta->>'record_type' = %s",
                (self.spec.kind, record_type),
            ).fetchall()
        return {int(r[0]) for r in rows}

    def _resolve_serves_scope(self, serves: Any) -> set[int]:
        """``args={'serves': 'quest:<id>'}`` → the live refs serving it.

        Accepts ``quest:<id>``, a ``qu<id>`` handle or a bare numeric id.
        The serving set is the src end of the quest's inbound ``serves``
        edges — the same listing ``get(kind='quest', view='served')``
        renders. Raises ``NotFound`` when the quest doesn't resolve
        (a named target must never degrade to an unfiltered search).
        """
        return serving_ref_ids(self.store, serves)

    def _serves_quest_id(self, serves: Any) -> int:
        """The ref_id of the quest ``serves=`` names — the parse +
        existence check :meth:`_resolve_serves_scope` shares with the
        SQL-side ``serves`` filters."""
        return serves_quest_id(self.store, serves)

    def _resolve_stamp_scope(self, stamp: str) -> set[int]:
        """``args={'stamp': '<meta key>'}`` → the live refs of this kind
        carrying that ``refs.meta`` key — the worker/enrichment stamps
        (``s2_enrich_failed``, ``s2_enriched_at``, …; gr517627)."""
        with self.store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT ref_id FROM refs WHERE kind = %s "
                "AND retired_at IS NULL AND meta ? %s",
                (self.spec.kind, stamp),
            ).fetchall()
        return {int(r[0]) for r in rows}

    def _resolve_quartile_scope(self, quartile: str) -> set[int]:
        """``args={'min_quartile': 'Q1'}`` → the live refs of this kind
        whose venue's LATEST Scimago SJR quartile is at least that good
        (``'Q2'`` keeps Q1 and Q2 venues; gr606422). Joins the paper's
        normalized ``meta.issn`` to the newest *SJR vintage* per ISSN —
        the newest ``venue_metrics`` row carrying SJR data
        (``sjr``/``sjr_quartile`` non-NULL, the same predicate the
        overview's SJR leg uses) so an OpenAlex-only snapshot row never
        shadows a real vintage — then checks THAT row's quartile.
        td609081: filtering NULL quartiles before the vintage pick let a
        venue whose newer SJR row is unquartiled keep its older ranking;
        a NULL latest quartile fails the ``<=`` and the venue drops out,
        honestly — the filter can only keep what the data attests."""
        norm = ISSN_NORMALISE_SQL % "r.meta->>'issn'"
        with self.store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT r.ref_id FROM refs r WHERE r.kind = %s "
                "AND r.retired_at IS NULL AND EXISTS ("
                "  SELECT 1 FROM ("
                "    SELECT DISTINCT ON (issn) issn, sjr_quartile "
                "    FROM venue_metrics "
                "    WHERE sjr IS NOT NULL OR sjr_quartile IS NOT NULL "
                "    ORDER BY issn, year DESC"
                f"  ) v WHERE v.issn = {norm} AND v.sjr_quartile <= %s"
                ")",
                (self.spec.kind, quartile),
            ).fetchall()
        return {int(r[0]) for r in rows}

    def _link_scope_kind(self, value: Any, arg: str) -> str:
        """``args={'linked_from'|'lacks': '<kind>'}`` — a kind slug.

        Validated against the ``kinds`` catalogue plus the declared
        spec registry (a kind that only ever existed in another process
        still filters, same posture as the ``chunk_kind`` catalogue
        check); an unknown slug refuses with the valid list.
        """
        if not isinstance(value, str) or not value.strip():
            raise BadInput(
                f'"{arg}": "<{arg}>" takes a kind slug, got {value!r}',
                next=f"{render_verb('search', self.spec.kind, **{arg: 'memory'})}",
            )
        slug = value.strip()
        from precis.utils import kind_facts

        known = {s.kind for s in kind_facts.all_declared_specs()}
        try:
            with self.store.pool.connection() as conn:
                known |= {
                    str(r[0]) for r in conn.execute("SELECT slug FROM kinds").fetchall()
                }
        except Exception:  # catalogue table missing — the spec set still stands
            log.debug("link-scope kind check: kinds table unread", exc_info=True)
        if slug not in known:
            raise BadInput(
                f'unknown kind {slug!r} for "{arg}": "<{arg}>"',
                options=sorted(known),
                next=f"{render_verb('search', self.spec.kind, **{arg: 'memory'})}",
            )
        return slug

    def _link_scope_clauses(
        self,
        *,
        linked_from: str | None,
        from_tags: list[str] | None,
        lacks: str | None,
    ) -> tuple[list[str], list[Any]]:
        """The shared link-cohort WHERE fragments (gr538073) via
        :func:`filtered_ref_clauses` — the listing, the cohort-id
        resolution and ``view='count'`` all describe the same set."""
        from precis.store._refs_ops import filtered_ref_clauses

        return filtered_ref_clauses(
            kind=self.spec.kind,
            linked_from_kind=linked_from,
            linked_from_tags=from_tags,
            lacks_kind=lacks,
        )

    def _resolve_link_scope_ids(
        self,
        *,
        linked_from: str | None,
        from_tags: list[str] | None,
        lacks: str | None,
    ) -> set[int]:
        """The link cohort as a ref-id set, for the ``include_ref_ids``
        channel (the ``q=`` path's composition, like
        :meth:`_resolve_serves_scope`)."""
        clauses, params = self._link_scope_clauses(
            linked_from=linked_from, from_tags=from_tags, lacks=lacks
        )
        with self.store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT r.ref_id FROM refs r WHERE " + " AND ".join(clauses),
                params,
            ).fetchall()
        return {int(r[0]) for r in rows}

    def _resolve_read_state_scope(
        self,
        *,
        unread: bool | None,
        ingested_after: datetime | None,
        ingested_before: datetime | None,
        id_min: int | None = None,
        id_max: int | None = None,
    ) -> set[int]:
        """``args={'unread'/'ingested_after'/'ingested_before'}`` → the
        live refs of this kind in the read-state cohort (gr653528).

        Same clauses :meth:`_render_read_state_search` lists and
        ``view='count'`` totals — resolved onto the ``include_ref_ids``
        channel for the q=/byline paths (the composition discipline
        ``_resolve_stamp_scope``/``_resolve_link_scope_ids`` set). The
        ``id_min``/``id_max`` bounds ride as SQL clauses rather than a
        materialized range so a wide ``id_max`` cursor doesn't hit the
        ranked-path's ``_ID_RANGE_HITS_CAP``."""
        if (
            ingested_after is not None
            and ingested_before is not None
            and ingested_after >= ingested_before
        ):
            raise BadInput(
                f"ingested_after={_iso_z(ingested_after)} is not "
                f"before ingested_before={_iso_z(ingested_before)}",
                next='"ingested_after": "2026-11-01", "ingested_before": "2026-11-13"',
            )
        from precis.store._refs_ops import filtered_ref_clauses

        clauses, params = filtered_ref_clauses(
            kind=self.spec.kind,
            unread=unread,
            ingested_after=ingested_after,
            ingested_before=ingested_before,
            id_min=id_min,
            id_max=id_max,
        )
        with self.store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT r.ref_id FROM refs r WHERE " + " AND ".join(clauses),
                params,
            ).fetchall()
        return {int(r[0]) for r in rows}

    def _include_ids_in_range(
        self,
        include_ref_ids: list[int] | None,
        *,
        id_lo: int | None,
        id_hi: int | None,
    ) -> list[int]:
        """Fold an ``id_min``/``id_max`` bound into ``include_ref_ids``.

        The materialization the numeric-ref kinds use for the same args
        (gr514477, :meth:`NumericRefHandler._include_ids_in_range`): the
        ranked and byline paths filter on the explicit id-list channel,
        so the range becomes the live ids inside it — intersected with
        any restriction already set. Past the cap the caller wants the
        id-bounded listing, not a giant ``ANY()`` array.
        """
        from precis.handlers._numeric_ref import _ID_RANGE_HITS_CAP

        kind = self.spec.kind
        count = self.store.count_refs(kind=kind, id_min=id_lo, id_max=id_hi)
        if count > _ID_RANGE_HITS_CAP:
            raise BadInput(
                f"the id range covers {count} {kind} entries — too many "
                "to bound a ranked search",
                next=(
                    f"enumerate it instead: {render_verb('search', kind, id_min='<id_min>', id_max='<id_max>')}"
                    " — the no-q listing "
                    "pages by ref id"
                ),
            )
        in_range = (
            {
                r.id
                for r in self.store.list_refs(
                    kind=kind, id_min=id_lo, id_max=id_hi, limit=count or 1
                )
            }
            if count
            else set()
        )
        merged = (
            in_range if include_ref_ids is None else in_range & set(include_ref_ids)
        )
        return sorted(merged)

    def _render_read_state_search(
        self,
        *,
        unread: bool | None,
        ingested_after: datetime | None,
        ingested_before: datetime | None,
        id_min: int | None,
        id_max: int | None,
        min_quartile: str | None,
        injected_scope: bool,
        tags: list[str] | None,
        from_tags: list[str] | None,
        linked_from: str | None,
        lacks: str | None,
        stamp: str | None,
        serves: str | None,
        has_fulltext: bool | None,
        record_type: str | None,
        ids: list[str] | None,
        include_ref_ids: list[int] | None,
        exclude_ref_ids: list[int] | None,
        exclude: list[str] | None,
        after: int | str | None,
        before: int | str | None,
        since: str | None,
        until: str | None,
        page: int,
        page_size: int,
    ) -> Response:
        """The no-``q=`` ``args={'unread'|'ingested_after'|
        'ingested_before'|'id_min'|'id_max'}`` door (gr653528): a paged
        listing of the read-state / id-bounded cohort — "papers landed
        since T that no ``read-paper:`` note closed" is a daily sweep's
        next batch, and ``unread`` + ``tags=`` pages the unread backlog
        through an anchor's vocabulary for the retro sweep.

        Every ref-level filter composes here (no early return drops
        one): ``tags=``/``linked_from``/``lacks`` ride
        :func:`filtered_ref_clauses` like the count view, ``stamp`` and
        ``serves`` add their own clause, and the id channels /
        ``exclude=`` / year / ``since``-``until`` windows come in
        through :meth:`_resolve_browse_filters` — same
        SQL-side-filters discipline as :meth:`_render_stamp_search`.

        Rows order by ``ref_id`` newest-first — a stable, unique,
        monotone key, unlike ``updated_at`` (a read or stamp move the
        row mid-walk) or a landing stamp (a bulk ingest mints many
        chunks in one transaction, so ``created_at`` ties). The
        ``next:`` continuation is therefore a keyset: the same call
        with ``id_max`` moved under this page's last row, reaching
        rows past the 100-deep ``page_size`` cap that the refused
        ``page=`` can't — and every active filter re-issues verbatim
        so the walk keeps the caller's cohort."""
        kind = self.spec.kind
        normalized_tags = Tag.normalize_filter(tags, kind=kind) if tags else None
        meta_eq: tuple[str, str] | None = None
        if record_type is not None:
            rt = str(record_type).strip().lower()
            if rt not in RECORD_TYPES:
                raise BadInput(
                    f"record_type= takes 'software' or 'dataset', got {record_type!r}",
                    options=sorted(RECORD_TYPES),
                    next=f"{render_verb('search', kind, record_type='software')}",
                )
            meta_eq = ("record_type", rt)
        if has_fulltext is not None and not isinstance(has_fulltext, bool):
            raise BadInput(
                f"has_fulltext must be a boolean, got {has_fulltext!r}",
                next='"has_fulltext": true keeps only refs with body chunks',
            )
        bf = self._resolve_browse_filters(
            include_ref_ids=include_ref_ids,
            exclude_ref_ids=exclude_ref_ids,
            exclude=exclude,
            after=after,
            before=before,
            since=since,
            until=until,
        )
        # ``ids=`` resolves onto the include channel like ``view='count'``
        # — a named-set cohort, never dropped.
        if ids:
            wanted = resolve_exclude_paper_ids(
                [str(i) for i in ids], store=self.store, kind=kind
            )
            bf["include_ref_ids"] = sorted(
                (set(bf["include_ref_ids"]) & set(wanted))
                if bf["include_ref_ids"] is not None
                else wanted
            )
        from precis.store._refs_ops import filtered_ref_clauses

        clauses, params = filtered_ref_clauses(
            kind=kind,
            tags=normalized_tags,
            exclude_tags=_junk_exclude(tags),
            linked_from_kind=linked_from,
            linked_from_tags=from_tags,
            lacks_kind=lacks,
            include_ref_ids=bf["include_ref_ids"],
            exclude_ref_ids=bf["exclude_ref_ids"],
            since=bf["since"],
            until=bf["until"],
            meta_eq=meta_eq,
            has_body=has_fulltext,
            year_from=bf["year_from"],
            year_to=bf["year_to"],
            unread=unread,
            ingested_after=ingested_after,
            ingested_before=ingested_before,
            id_min=id_min,
            id_max=id_max,
        )
        if stamp is not None:
            clauses.append("r.meta ? %s")
            params.append(stamp)
        if serves is not None:
            clauses.append(
                "EXISTS (SELECT 1 FROM links l WHERE l.dst_ref_id = %s "
                "AND l.relation = 'serves' AND l.src_ref_id = r.ref_id)"
            )
            params.append(self._serves_quest_id(serves))
        where = " AND ".join(clauses)
        page_size = max(1, int(page_size))
        offset = max(0, (int(page) - 1) * page_size)
        with self.store.pool.connection() as conn:
            total_row = conn.execute(
                f"SELECT count(*) FROM refs r WHERE {where}", params
            ).fetchone()
            total = int((total_row or (0,))[0])
            rows = conn.execute(
                "SELECT r.ref_id, r.title, r.meta->>'year' "
                f"FROM refs r WHERE {where} "
                "ORDER BY r.ref_id DESC LIMIT %s OFFSET %s",
                [*params, page_size, offset],
            ).fetchall()
        scope_bits: list[str] = []
        if unread is not None:
            scope_bits.append("unread" if unread else "read")
        if ingested_after is not None or ingested_before is not None:
            ilo = _iso_z(ingested_after) if ingested_after else "…"
            ihi = _iso_z(ingested_before) if ingested_before else "…"
            scope_bits.append(f"ingested [{ilo}, {ihi})")
        if id_min is not None or id_max is not None:
            scope_bits.append(
                f"id [{id_min if id_min is not None else '…'}, "
                f"{id_max if id_max is not None else '…'}]"
            )
        if normalized_tags:
            scope_bits.append(f"tagged {list(tags or [])}")
        if linked_from is not None:
            tag_note = (
                f" tagged {[tag_filter_echo(t) for t in from_tags]}"
                if from_tags
                else ""
            )
            scope_bits.append(f"linked from {linked_from}{tag_note}")
        if lacks is not None:
            scope_bits.append(f"no {lacks} link")
        if stamp is not None:
            scope_bits.append(f"stamped {stamp!r}")
        if serves is not None:
            scope_bits.append(f"serves {serves}")
        if has_fulltext is not None:
            scope_bits.append(f"has_fulltext={has_fulltext}")
        if record_type is not None:
            scope_bits.append(f"record_type={meta_eq[1] if meta_eq else record_type}")
        if min_quartile is not None:
            scope_bits.append(f"min_quartile={min_quartile}")
        scope = " · ".join(scope_bits)
        if not rows:
            body = f"no live {kind} entries ({scope})"
            body += render_next_section(
                [
                    (
                        f"{render_verb('search', kind, q='your topic')}",
                        "drop the read-state filter and search by topic instead",
                    ),
                ]
            )
            return Response(body=body, result_count=0)
        suffix = "" if total <= len(rows) and page == 1 else f" of {total}"
        noun = "entry" if len(rows) == 1 else "entries"
        lines = [f"# {len(rows)} {kind} {noun} ({scope}){suffix}"]
        ref_sizes = self.store.chunks.body_byte_counts(
            [int(ref_id) for ref_id, _title, _year in rows]
        )
        table_rows = []
        for ref_id, title, year in rows:
            handle = handle_registry.format_handle(kind, int(ref_id))
            preview = _excerpt(title_md(title or ""), limit=80)
            table_rows.append(
                {
                    "handle": handle,
                    "year": f"({year})" if year else "",
                    "preview": preview,
                    "size": _size_cell(ref_sizes.get(int(ref_id), 0)),
                }
            )
        lines.append(
            render_agent_table(table_rows, schema=["handle", "year", "preview", "size"])
        )
        body = "\n".join(lines)
        next_ops: list[tuple[str, str]] = []
        if offset + len(rows) < total:
            # The verb refuses ``page=`` (gr530420, gr634204): the
            # continuation is a keyset — ``id_max`` moves under this
            # page's last (smallest) id and every active filter
            # re-issues verbatim. The dispatch-injected cohorts can't
            # respell (cited=/uncited=/hubbed= resolve to id lists
            # before the handler sees them), so the note names them
            # for the caller to re-add.
            args_bits: dict[str, Any] = {}
            if unread is not None:
                args_bits["unread"] = unread
            if ingested_after is not None:
                args_bits["ingested_after"] = _iso_z(ingested_after)
            if ingested_before is not None:
                args_bits["ingested_before"] = _iso_z(ingested_before)
            if id_min is not None:
                args_bits["id_min"] = id_min
            if linked_from is not None:
                args_bits["linked_from"] = linked_from
            if lacks is not None:
                args_bits["lacks"] = lacks
            if stamp is not None:
                args_bits["stamp"] = stamp
            if serves is not None:
                args_bits["serves"] = serves
            if has_fulltext is not None:
                args_bits["has_fulltext"] = has_fulltext
            if meta_eq is not None:
                args_bits["record_type"] = meta_eq[1]
            if min_quartile is not None:
                args_bits["min_quartile"] = min_quartile
            args_bits["id_max"] = int(rows[-1][0]) - 1
            kw_bits: dict[str, Any] = {}
            # With ``linked_from`` set the caller's ``tags=`` narrowed
            # the *source* refs — it arrived here as ``from_tags``, so
            # it re-issues under the same ``tags=`` spelling, re-spelled
            # via :func:`tag_filter_echo`; the plain tag cohort echoes
            # the caller list verbatim. Either way replayable spellings
            # only — the normalized ``~``/``=OPEN:`` emissions don't
            # parse back (gr802627 review).
            emit_tags = (
                [tag_filter_echo(t) for t in from_tags or []]
                if linked_from is not None
                else list(tags or [])
            )
            if emit_tags:
                kw_bits["tags"] = emit_tags
            if ids:
                kw_bits["ids"] = list(ids)
            if exclude:
                kw_bits["exclude"] = list(exclude)
            if after is not None:
                kw_bits["after"] = after
            if before is not None:
                kw_bits["before"] = before
            if since is not None:
                kw_bits["since"] = since
            if until is not None:
                kw_bits["until"] = until
            kw_bits["page_size"] = page_size
            next_call = f"{render_verb('search', kind, **kw_bits, args=args_bits)}"
            note = "see more entries (walk back past the last id)"
            if injected_scope:
                note += " — re-add your cited=/uncited=/hubbed= scope"
            next_ops.append((next_call, note))
        next_ops.append(
            (
                f"{render_verb('get', None, id=str(handle_registry.format_handle(kind, int(rows[0][0]))))}",
                "open one paper from the list (paste any handle above)",
            )
        )
        body += render_next_section(next_ops)
        return Response(body=body, result_count=len(rows))

    def _render_link_scope_search(
        self,
        *,
        linked_from: str | None,
        from_tags: list[str] | None,
        lacks: str | None,
        stamp: str | None,
        include_ref_ids: list[int] | None,
        exclude_ref_ids: list[int] | None,
        exclude: list[str] | None,
        after: int | str | None,
        before: int | str | None,
        since: str | None,
        until: str | None,
        page: int,
        page_size: int,
    ) -> Response:
        """The no-``q=`` ``args={'linked_from'/'lacks': '<kind>'}`` door
        (gr538073): a paged listing of the link cohort — "papers a
        memory cites that no finding picked up" — with the honest
        filtered total in the headline. Same rendering discipline as
        :meth:`_render_stamp_search`: SQL-side filters, page_size-bound,
        and the other browse filters (id channels, ``exclude=``, year
        and created windows) still intersect the cohort."""
        kind = self.spec.kind
        clauses, params = self._link_scope_clauses(
            linked_from=linked_from, from_tags=from_tags, lacks=lacks
        )
        if stamp is not None:
            clauses.append("r.meta ? %s")
            params.append(stamp)
        for ex_tag in _junk_exclude(None) or []:
            ex_frag, ex_params = build_tag_filter([ex_tag], ref_alias="r")
            clauses.append(f"NOT ({ex_frag})")
            params.extend(ex_params)
        bf = self._resolve_browse_filters(
            include_ref_ids=include_ref_ids,
            exclude_ref_ids=exclude_ref_ids,
            exclude=exclude,
            after=after,
            before=before,
            since=since,
            until=until,
        )
        if bf["include_ref_ids"] is not None:
            clauses.append("r.ref_id = ANY(%s)")
            params.append(list(bf["include_ref_ids"]))
        if bf["exclude_ref_ids"]:
            clauses.append("NOT (r.ref_id = ANY(%s))")
            params.append(bf["exclude_ref_ids"])
        clauses.extend(_year_range_clauses(bf["year_from"], bf["year_to"]))
        if bf["since"] is not None:
            clauses.append("r.created_at >= %s")
            params.append(bf["since"])
        if bf["until"] is not None:
            clauses.append("r.created_at < %s")
            params.append(bf["until"])
        where = " AND ".join(clauses)
        page_size = max(1, int(page_size))
        offset = max(0, (int(page) - 1) * page_size)
        with self.store.pool.connection() as conn:
            total_row = conn.execute(
                f"SELECT count(*) FROM refs r WHERE {where}", params
            ).fetchone()
            total = int((total_row or (0,))[0])
            rows = conn.execute(
                "SELECT r.ref_id, r.title, r.meta->>'year' "
                f"FROM refs r WHERE {where} "
                "ORDER BY r.updated_at DESC, r.ref_id LIMIT %s OFFSET %s",
                [*params, page_size, offset],
            ).fetchall()
        scope_bits: list[str] = []
        if linked_from is not None:
            tag_note = (
                f" tagged {[tag_filter_echo(t) for t in from_tags]}"
                if from_tags
                else ""
            )
            scope_bits.append(f"linked from {linked_from}{tag_note}")
        if lacks is not None:
            scope_bits.append(f"no {lacks} link")
        scope = " · ".join(scope_bits)
        if not rows:
            body = f"no live {kind} entries ({scope})"
            body += render_next_section(
                [
                    (
                        f"{render_verb('search', kind, q='your topic')}",
                        "drop the link filter and search by topic instead",
                    ),
                ]
            )
            return Response(body=body, result_count=0)
        suffix = "" if total <= len(rows) and page == 1 else f" of {total}"
        noun = "entry" if len(rows) == 1 else "entries"
        lines = [f"# {len(rows)} {kind} {noun} ({scope}){suffix}"]
        table_rows = []
        for ref_id, title, year in rows:
            handle = handle_registry.format_handle(kind, int(ref_id))
            preview = _excerpt(title_md(title or ""), limit=80)
            table_rows.append(
                {
                    "handle": handle,
                    "year": f"({year})" if year else "",
                    "preview": preview,
                }
            )
        lines.append(
            render_agent_table(table_rows, schema=["handle", "year", "preview"])
        )
        body = "\n".join(lines)
        args_bit = {
            k: v
            for k, v in (("linked_from", linked_from), ("lacks", lacks))
            if v is not None
        }
        next_ops: list[tuple[str, str]] = []
        # The verb refuses ``page=`` (gr530420, gr634204): a "next page"
        # row would advertise a call that errors. Raising ``page_size``
        # is the one honest continuation; the doubling clamps at the
        # 100-row search cap (tools/core.py refuses above it), and at the
        # cap itself nothing is offered.
        if offset + len(rows) < total and page_size < 100:
            next_ops.append(
                (
                    f"{render_verb('search', kind, args=args_bit, page_size=min(100, page_size * 2))}",
                    "see more entries (raise page_size)",
                )
            )
        next_ops.append(
            (
                f"{render_verb('get', None, id=str(handle_registry.format_handle(kind, int(rows[0][0]))))}",
                "open one paper from the list (paste any handle above)",
            )
        )
        body += render_next_section(next_ops)
        return Response(body=body, result_count=len(rows))

    def _resolve_browse_filters(
        self,
        *,
        include_ref_ids: list[int] | None,
        exclude_ref_ids: list[int] | None,
        exclude: list[str] | None,
        after: int | str | None,
        before: int | str | None,
        since: str | None,
        until: str | None,
    ) -> dict[str, Any]:
        """Resolve the raw search kwargs a queryless listing must honour
        (r2 S2 — never drop one silently) into store/clause-ready values:
        the ``include_ref_ids`` channel passed through (``None`` = no
        restriction, an empty list = zero hits), ``uncited=`` +
        ``exclude=`` merged into one drop set, ``after=``/``before=`` as
        publish-year bounds, and ``since=``/``until=`` as a created_at
        window (until exclusive). Both no-q doors resolve here so the
        two can't drift."""
        kind = self.spec.kind
        drop_ids = set(exclude_ref_ids or ())
        if exclude:
            drop_ids |= set(
                resolve_exclude_paper_ids(
                    [str(e) for e in exclude], store=self.store, kind=kind
                )
            )
        year_from = _coerce_search_year(after, "after")
        year_to = _coerce_search_year(before, "before")
        if year_from is not None and year_to is not None and year_from > year_to:
            raise BadInput(
                f"after={year_from} is later than before={year_to}",
                next=f"{render_verb('search', kind, q='…', after=2019, before=2023)}",
            )
        from precis.handlers._numeric_ref import _parse_window_bound

        return {
            "include_ref_ids": include_ref_ids,
            "exclude_ref_ids": sorted(drop_ids) or None,
            "year_from": year_from,
            "year_to": year_to,
            "since": _parse_window_bound(since, "since"),
            "until": _parse_window_bound(until, "until"),
        }

    def _render_stamp_search(
        self,
        *,
        stamp: str,
        tags: list[str] | None,
        serves: str | None,
        has_fulltext: bool | None,
        record_type: str | None,
        include_ref_ids: list[int] | None,
        exclude_ref_ids: list[int] | None,
        exclude: list[str] | None,
        after: int | str | None,
        before: int | str | None,
        since: str | None,
        until: str | None,
        page: int,
        page_size: int,
    ) -> Response:
        """The no-``q=`` ``args={'stamp': …}`` door (gr517627): a paged
        ids+count listing of the stamp cohort — the verifier's "which
        papers carry this stamp" question without SQL. Each row shows
        the handle, the (truncated) stamp value, and the title.

        The cohort filter lives in SQL (``meta ? %s``), not a Python id
        array, and the other filter args still apply — a stamp cohort
        intersected by ``tags=`` / ``serves=`` / ``record_type=`` /
        ``has_fulltext=`` / the include+exclude id channels /
        ``exclude=`` / ``after=``/``before=`` / ``since=``/``until=``
        lists the *filtered* cohort with an honest total (ruling: no
        early return that drops them)."""
        kind = self.spec.kind
        clauses = ["r.retired_at IS NULL", "r.kind = %s", "r.meta ? %s"]
        params: list[Any] = [kind, stamp]
        normalized_tags = Tag.normalize_filter(tags, kind=kind) if tags else None
        if normalized_tags:
            tag_frag, tag_params = build_tag_filter(normalized_tags, ref_alias="r")
            clauses.append(tag_frag)
            params.extend(tag_params)
        if _junk_exclude(tags):
            ex_frag, ex_params = build_tag_filter(["JUNK:junk"], ref_alias="r")
            clauses.append(f"NOT ({ex_frag})")
            params.extend(ex_params)
        if serves is not None:
            clauses.append(
                "EXISTS (SELECT 1 FROM links l WHERE l.dst_ref_id = %s "
                "AND l.relation = 'serves' AND l.src_ref_id = r.ref_id)"
            )
            params.append(self._serves_quest_id(serves))
        if has_fulltext is not None:
            if not isinstance(has_fulltext, bool):
                raise BadInput(
                    f"has_fulltext must be a boolean, got {has_fulltext!r}",
                    next='"has_fulltext": true keeps only refs with body chunks',
                )
            clauses.append(
                has_body_sql("r") if has_fulltext else f"NOT {has_body_sql('r')}"
            )
        if record_type is not None:
            rt = str(record_type).strip().lower()
            if rt not in RECORD_TYPES:
                raise BadInput(
                    f"record_type= takes 'software' or 'dataset', got {record_type!r}",
                    options=sorted(RECORD_TYPES),
                    next='search {"t": "paper", "record_type": "software"}',
                )
            clauses.append("r.meta->>'record_type' = %s")
            params.append(rt)
        bf = self._resolve_browse_filters(
            include_ref_ids=include_ref_ids,
            exclude_ref_ids=exclude_ref_ids,
            exclude=exclude,
            after=after,
            before=before,
            since=since,
            until=until,
        )
        if bf["include_ref_ids"] is not None:
            clauses.append("r.ref_id = ANY(%s)")
            params.append(list(bf["include_ref_ids"]))
        if bf["exclude_ref_ids"]:
            clauses.append("NOT (r.ref_id = ANY(%s))")
            params.append(bf["exclude_ref_ids"])
        clauses.extend(_year_range_clauses(bf["year_from"], bf["year_to"]))
        if bf["since"] is not None:
            clauses.append("r.created_at >= %s")
            params.append(bf["since"])
        if bf["until"] is not None:
            clauses.append("r.created_at < %s")
            params.append(bf["until"])
        where = " AND ".join(clauses)
        page_size = max(1, int(page_size))
        offset = max(0, (int(page) - 1) * page_size)
        with self.store.pool.connection() as conn:
            total_row = conn.execute(
                f"SELECT count(*) FROM refs r WHERE {where}", params
            ).fetchone()
            total = int((total_row or (0,))[0])
            rows = conn.execute(
                "SELECT r.ref_id, r.title, left(coalesce(r.meta->>%s, ''), 40) "
                f"FROM refs r WHERE {where} "
                "ORDER BY r.updated_at DESC, r.ref_id LIMIT %s OFFSET %s",
                [stamp, *params, page_size, offset],
            ).fetchall()
        if not rows:
            body = f"no live {kind} entries stamped {stamp!r}"
            body += render_next_section(
                [
                    (
                        f"{render_verb('search', kind, view='count', group_by='meta.<key>')}",
                        "facet the corpus on a meta key instead",
                    ),
                ]
            )
            return Response(body=body, result_count=0)
        suffix = "" if total <= len(rows) and page == 1 else f" of {total}"
        noun = "entry" if len(rows) == 1 else "entries"
        lines = [f"# {len(rows)} {kind} {noun} stamped {stamp!r}{suffix}"]
        table_rows = []
        for ref_id, title, stamp_val in rows:
            handle = handle_registry.format_handle(kind, int(ref_id))
            preview = _excerpt(title_md(title or ""), limit=80)
            table_rows.append(
                {
                    "handle": handle,
                    "stamp": f"= {stamp_val}" if stamp_val else "",
                    "preview": preview,
                }
            )
        lines.append(
            render_agent_table(table_rows, schema=["handle", "stamp", "preview"])
        )
        body = "\n".join(lines)
        next_ops: list[tuple[str, str]] = []
        # The verb refuses ``page=`` (gr530420, gr634204): a "next page"
        # row would advertise a call that errors. Raising ``page_size``
        # is the one honest continuation; the doubling clamps at the
        # 100-row search cap (tools/core.py refuses above it), and at the
        # cap itself nothing is offered.
        if offset + len(rows) < total and page_size < 100:
            next_ops.append(
                (
                    f"{render_verb('search', kind, stamp=stamp, page_size=min(100, page_size * 2))}",
                    "see more entries (raise page_size)",
                )
            )
        next_ops.append(
            (
                f"{render_verb('get', None, id=str(handle_registry.format_handle(kind, int(rows[0][0]))))}",
                "open one paper from the list (paste any handle above)",
            )
        )
        body += render_next_section(next_ops)
        return Response(body=body, result_count=len(rows))

    # -- count / ingest-state views (gr500649 / gr500651 / gr500643) ---------

    def _count_view(
        self,
        *,
        q: str | None,
        tags: list[str] | None,
        group_by: Any,
        agg: str | None = None,
        since: str | datetime | None,
        until: str | datetime | None,
        exclude_ref_ids: list[int] | None,
        include_ref_ids: list[int] | None,
        linked_from_kind: str | None = None,
        linked_from_tags: list[str] | None = None,
        lacks_kind: str | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        meta_eq: tuple[str, str] | None = None,
        has_body: bool | None = None,
        extra_filters: list[str] | None = None,
        unread: bool | None = None,
        ingested_after: datetime | None = None,
        ingested_before: datetime | None = None,
        id_min: int | None = None,
        id_max: int | None = None,
    ) -> Response:
        """``search(kind='paper', view='count')`` — filtered total + facets.

        Same store query and facet grammar as the numeric-ref kinds
        (``_numeric_ref._count_view``); ``q=`` matches titles or any live
        body chunk. ``group_by='tag:<axis>'`` / ``'meta.<key>'`` /
        ``'fulltext'`` facet — ``'fulltext'`` buckets papers
        ``full-text | thin-text | card-only | stub`` (the
        ``view='status'`` vocabulary) and trails a ``passages:`` line
        counting live body chunks over the same filtered set
        (gr518168, gr608581).

        The ref-level cohort args the listing paths take all compose
        here (gr605583): ``serves=``/``stamp=``/``ids=`` arrive already
        folded into ``include_ref_ids``, ``record_type=`` as
        ``meta_eq``, ``has_fulltext=`` as ``has_body`` and
        ``after=``/``before=`` as the ``r.year`` bounds;
        ``extra_filters`` carries their headline labels.
        """
        from precis.handlers._numeric_ref import (
            _COUNT_GROUP_LIMIT,
            _count_agg_cells,
            _count_facet_label,
            _parse_count_aggs,
            _parse_count_facets,
            _parse_window_bound,
        )
        from precis.utils.next_block import render_next_section

        kind = self.spec.kind
        facets = _parse_count_facets(group_by)
        aggs = _parse_count_aggs(agg, facets)
        since_dt = _parse_window_bound(since, "since")
        until_dt = _parse_window_bound(until, "until")
        normalized = Tag.normalize_filter(tags, kind=kind) if tags else None
        total, groups = self.store.count_refs_facets(
            kind=kind,
            tags=normalized,
            q=q,
            q_in_chunks=True,
            linked_from_kind=linked_from_kind,
            linked_from_tags=linked_from_tags,
            lacks_kind=lacks_kind,
            include_ref_ids=include_ref_ids,
            exclude_ref_ids=exclude_ref_ids,
            facets=facets,
            aggs=aggs,
            group_limit=_COUNT_GROUP_LIMIT,
            since=since_dt,
            until=until_dt,
            meta_eq=meta_eq,
            has_body=has_body,
            year_from=year_from,
            year_to=year_to,
            exclude_tags=_junk_exclude(tags),
            unread=unread,
            ingested_after=ingested_after,
            ingested_before=ingested_before,
            id_min=id_min,
            id_max=id_max,
        )
        filters: list[str] = []
        if q and q.strip():
            filters.append(f"q={q!r}")
        if normalized:
            # Echo the caller spellings — the normalized ``~``/``=OPEN:``
            # emissions are filter-only syntax, not a readable scope
            # (gr802627 review).
            filters.append(f"tags={list(tags or [])!r}")
        if since_dt is not None or until_dt is not None:
            lo = _iso_z(since_dt) if since_dt else "…"
            hi = _iso_z(until_dt) if until_dt else "…"
            filters.append(f"created [{lo}, {hi})")
        if id_min is not None or id_max is not None:
            filters.append(
                f"id [{id_min if id_min is not None else '…'}, "
                f"{id_max if id_max is not None else '…'}]"
            )
        if year_from is not None or year_to is not None:
            ylo = year_from if year_from is not None else "…"
            yhi = year_to if year_to is not None else "…"
            filters.append(f"year [{ylo}, {yhi}]")
        if meta_eq is not None:
            filters.append(f"meta.{meta_eq[0]}={meta_eq[1]!r}")
        filters.extend(extra_filters or [])
        head = f"# {total} {kind} entr{'y' if total == 1 else 'ies'}"
        if filters:
            head += f" ({', '.join(filters)})"
        parts = [head]
        if facets:
            parts.append("")
            parts.append(" × ".join(_count_facet_label(f) for f in facets) + ":")
            for vals, n, span in groups:
                label = " | ".join(v if v is not None else "(none)" for v in vals)
                parts.append(
                    f"  {label}: {n}" + _count_agg_cells(aggs, span.aggregates)
                )
            if len(groups) == _COUNT_GROUP_LIMIT:
                parts.append(f"  … (top {_COUNT_GROUP_LIMIT} groups by count)")
            if any(ft == "fulltext" for ft, _k in facets):
                # The facet counts *papers*; a grant-style "how many
                # full-text papers and passages" also wants the passage
                # total over the same filtered set (gr518168).
                passages = self.store.count_body_chunks(
                    kind=kind,
                    tags=normalized,
                    q=q,
                    q_in_chunks=True,
                    linked_from_kind=linked_from_kind,
                    linked_from_tags=linked_from_tags,
                    lacks_kind=lacks_kind,
                    include_ref_ids=include_ref_ids,
                    exclude_ref_ids=exclude_ref_ids,
                    since=since_dt,
                    until=until_dt,
                    meta_eq=meta_eq,
                    has_body=has_body,
                    year_from=year_from,
                    year_to=year_to,
                    exclude_tags=_junk_exclude(tags),
                    unread=unread,
                    ingested_after=ingested_after,
                    ingested_before=ingested_before,
                    id_min=id_min,
                    id_max=id_max,
                )
                parts.append(f"  passages: {passages} live body chunks")
        else:
            parts.append(
                render_next_section(
                    [
                        (
                            f"{render_verb('search', kind, view='count', group_by='tag:studytype')}",
                            "facet by a tag axis (or 'meta.<key>')",
                        ),
                        (
                            f"{render_verb('search', kind, view='ingest')}",
                            "full-text vs card-only landings per day",
                        ),
                    ]
                )
            )
        return Response(body="\n".join(parts), result_count=total)

    def _require_paper_kind(self, view: str) -> None:
        if self.spec.kind != "paper":
            raise BadInput(
                f"view={view!r} is paper-only (kind={self.spec.kind!r})",
                next=f"{render_verb('search', 'paper', view=view)}",
            )

    def _fetch_status_view(self, ids: list[str] | None) -> Response:
        """``search(kind='paper', view='status', ids=[…])`` — one row per
        *input* id in input order: each ``asked`` id maps to its paper's
        body state (full-text / thin-text / card-only / stub), DOI
        (arxiv/s2 fallback), title, has-PDF, and the newest fetcher
        outcome (gr685134). A ``dr…``/``dc…`` container id
        resolves to every cited paper yet still gets ONE row, each
        paper's status a ``; ``-separated segment; a repeat of a paper
        already shown reads ``same as <asked>`` and a miss reads
        ``unresolved`` (gr608579). Full-text = live
        non-card, non-references body chunks; thin-text = at most
        :data:`~precis.store._body_predicate.THIN_BODY_MAX_CHUNKS` of
        them with a ``no_oa_version`` newest fetcher verdict — an
        abstract or skeleton, not article body (gr608581); ``card_*``
        chunks are abstract/title cards only."""
        from precis.utils.next_block import render_next_section

        self._require_paper_kind("status")
        if isinstance(ids, str):
            ids = [ids]
        if not ids:
            raise BadInput(
                "view='status' needs ids= (paper handles, slugs or DOIs)",
                next='search {"t": "paper", "view": "status", "ids": ["pa123", "wang2020state"]}',
            )
        if len(ids) > _STATUS_MAX_IDS:
            raise BadInput(
                f"ids= has {len(ids)} entries, max {_STATUS_MAX_IDS}",
                next=f"split the list into pages of up to {_STATUS_MAX_IDS}",
            )
        asked_ids = [str(i) for i in ids]
        # Resolve each input separately so every asked id maps to its own
        # row (gr608579): a ``pc`` chunk handle lands on its owning paper,
        # a slug/DOI on the ref itself, a ``dr``/``dc`` container on every
        # cited paper. The old one-set resolution collapsed repeats, so
        # "178 of 190 ids resolved" meant duplicates, not misses — and no
        # input->output trace survived to tell which was which.
        per_input: list[tuple[str, list[int]]] = [
            (asked, sorted(resolve_exclude_paper_ids([asked], store=self.store)))
            for asked in asked_ids
        ]
        all_ref_ids = sorted({rid for _a, rids in per_input for rid in rids})
        status_by_id = {
            r["ref_id"]: r for r in self.store.paper_fetch_status(all_ref_ids)
        }
        counts: dict[str, int] = {}
        seen: dict[int, str] = {}
        unresolved: list[str] = []
        n_dup = 0
        row_lines: list[str] = []
        for asked, rids in per_input:
            live = [rid for rid in rids if rid in status_by_id]
            if not live:
                unresolved.append(asked)
                row_lines.append(f"  {asked}  unresolved")
                continue
            fresh = [rid for rid in live if rid not in seen]
            if not fresh:
                # Every paper this id resolves to was already shown by
                # an earlier input — one ``same as`` row naming the
                # antecedent input(s), never a re-print of the cells.
                antecedents = ", ".join(dict.fromkeys(seen[rid] for rid in live))
                row_lines.append(f"  {asked}  same as {antecedents}")
                n_dup += 1
                continue
            # One row per input even when a ``dr…``/``dc…`` container
            # resolves to several papers: each cited paper's status is a
            # ``; ``-separated segment inside the single row — row N
            # still answers id N.
            segments: list[str] = []
            for rid in live:
                h = handle_registry.format_handle("paper", rid)
                if rid in seen:
                    segments.append(f"{h} same as {seen[rid]}")
                    continue
                seen[rid] = asked
                r = status_by_id[rid]
                counts[r["body"]] = counts.get(r["body"], 0) + 1
                last = (
                    f"{r['last_event']} {r['last_ts'][:16]}Z ({r['last_source']})"
                    if r["last_event"]
                    else "never tried"
                )
                inbox = ""
                if event := r.get("inbox_event"):
                    payload = r.get("inbox_payload") or {}
                    other = next(
                        (
                            payload[key]
                            for key in (
                                "record_ref_id",
                                "survivor_ref_id",
                                "stub_ref_id",
                            )
                            if isinstance(payload.get(key), int)
                        ),
                        None,
                    )
                    inbox = f"  inbox: {event.removeprefix('stub_').replace('_', ' ')}"
                    if other is not None and other != rid:
                        inbox += f" pa{other}"
                    if reason := payload.get("reason"):
                        inbox += f" ({reason})"
                pdf = "pdf" if r["has_pdf"] else "no-pdf"
                title = _excerpt(
                    title_md((r["title"] or "").split("\n", 1)[0].strip()),
                    limit=80,
                )
                segments.append(
                    f"{h}  [{r['cite_key'] or h}]  {r['doi'] or '—'}  {r['body']}"
                    f" ({r['full_chunks']} body chunks)  {pdf}  fetch: {last}{inbox}"
                    + (f"  — {title}" if title else "")
                )
            row_lines.append(f"  {asked} -> " + "; ".join(segments))
        lines = [
            f"fetch status — {len(asked_ids)} ids -> {len(seen)} papers "
            f"({n_dup} duplicate inputs, {len(unresolved)} unresolved)",
            "",
            *row_lines,
        ]
        if unresolved:
            lines.append("")
            lines.append("unresolved: " + ", ".join(unresolved))
        summary = " · ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "none"
        if unresolved:
            summary += f" · {len(unresolved)} unresolved"
        lines.append("")
        lines.append(f"summary: {summary}")
        lines.append(
            render_next_section(
                [
                    (
                        'search {"t": "paper", "view": "stubs"}',
                        "the papers still to get",
                    ),
                    (
                        'get {"path": "paper/get", "id": "<handle>", "view": "log"}',
                        "full event log",
                    ),
                ]
            )
        )
        return Response(body="\n".join(lines), result_count=len(seen))

    def _ingest_rate_view(self, days: int | None) -> Response:
        """``search(kind='paper', view='ingest', days=N)`` — is ingestion
        landing papers? Per-UTC-day full-text vs card-only landings."""
        from datetime import timedelta

        from precis.utils.next_block import render_next_section

        self._require_paper_kind("ingest")
        n = 14 if days is None else days
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 90:
            raise BadInput(
                f"days must be an integer 1..90, got {days!r}",
                next='search {"t": "paper", "view": "ingest", "days": 14}',
            )
        now = datetime.now(UTC)
        since = (now - timedelta(days=n - 1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        rows = self.store.paper_ingest_rate(since=since)
        tot_full = sum(f for _d, f, _k in rows)
        tot_card = sum(k for _d, _f, k in rows)
        lines = [
            f"# paper landings, last {n} days (UTC, since {since:%Y-%m-%d}): "
            f"{tot_full} full-text · {tot_card} card-only",
            "full-text = first non-card, non-references body chunk created that "
            "day; card-only = created that day, only card_* chunks so far",
            "",
        ]
        if not rows:
            lines.append("  no landings in the window")
        for d, f, k in rows:
            lines.append(f"  {d}: {f} full-text · {k} card-only")
        lines.append(
            render_next_section(
                [
                    (
                        'search {"t": "paper", "view": "status", "ids": []}',
                        "per-paper body state + last fetch outcome",
                    ),
                    (
                        'search {"t": "paper", "view": "stubs"}',
                        "the still-to-get backlog",
                    ),
                ]
            )
        )
        return Response(body="\n".join(lines), result_count=tot_full + tot_card)

    # -- search_hits: structured form for cross-kind merge -------------------

    def search_hits(  # type: ignore[override]
        self,
        *,
        q: str,
        tags: list[str] | None = None,
        page_size: int = 10,
        exclude: list[str] | None = None,
        query_vec: list[float] | None = None,
        mode: str | None = None,
        # dispatch-injected (see runtime.dispatch._resolve_uncited_exclude,
        # ``search(uncited=<draft>)``): already-resolved ref_ids to drop,
        # merged with the ``exclude=`` slug resolution below. Declared
        # explicitly (not swallowed by ``**_kw``) so the cross-kind fan-out
        # never silently loses the filter for this kind.
        exclude_ref_ids: list[int] | None = None,
        # dispatch-injected (see runtime.dispatch._resolve_cited_include /
        # ._resolve_hubbed_facet): the inclusion mirror. ``None`` means no
        # restriction; an empty list means "restricted to zero sources".
        include_ref_ids: list[int] | None = None,
        # ``args={'min_quartile': 'Qn'}`` (gr606422) — the same venue
        # cohort :meth:`search` applies, resolved onto the include
        # channel here so the cross-kind fan-out honours it too (an
        # out-of-vocabulary value raises BadInput, same boundary).
        min_quartile: str | None = None,
        # ``args={'unread'/'ingested_after'/'ingested_before'}``
        # (gr653528) — the same read-state cohort :meth:`search`
        # applies, resolved onto the include channel for the fan-out.
        unread: bool | None = None,
        ingested_after: str | datetime | None = None,
        ingested_before: str | datetime | None = None,
        # ``args={'id_min'/'id_max'}`` — same ref-id bounds: folded into
        # the read-state cohort when one resolves, else materialized
        # onto the include channel like ``serves=`` (the
        # ``_ID_RANGE_HITS_CAP`` refusal redirects wide ranges to the
        # no-q listing, same as :meth:`search`).
        id_min: int | str | None = None,
        id_max: int | str | None = None,
        **_kw: Any,
    ) -> list[SearchHit]:
        """Block-level fused search returned as ``SearchHit``s.

        Same engine as :meth:`search`, but skips the per-handler
        rendering and surfaces the structured rows so the runtime
        cross-kind dispatcher can RRF-fuse them with hits from
        other kinds.  ``scope=`` is intentionally omitted — cross-
        kind merge has no per-paper scope.

        ``exclude=`` mirrors the ``search`` shape (coarse, ref-level
        slug list, plus the ``dr…``/``dc…`` draft-container forms
        ``resolve_exclude_paper_ids`` supports). Cross-kind callers can
        pass it through so pagination works across the merged stream.
        ``exclude_ref_ids=`` is the pre-resolved numeric complement
        (``uncited=``'s closure). ``include_ref_ids=`` is the pre-resolved
        inclusion set (``cited=``'s closure, or ``hubbed=True``'s set) —
        threaded straight through (no ``include=`` slug counterpart to
        merge with).
        """
        if not (q and q.strip()):
            return []
        if min_quartile is not None:
            qn = str(min_quartile).strip().upper()
            if qn not in ("Q1", "Q2", "Q3", "Q4"):
                raise BadInput(
                    f"\"min_quartile\": \"<min_quartile>\" takes 'Q1'–'Q4', got {min_quartile!r}",
                    options=["Q1", "Q2", "Q3", "Q4"],
                    next=f"{render_verb('search', self.spec.kind, q='…', min_quartile='Q1')}",
                )
            quartiled = self._resolve_quartile_scope(qn)
            include_ref_ids = sorted(
                (set(include_ref_ids) & quartiled)
                if include_ref_ids is not None
                else quartiled
            )
        if unread is not None and not isinstance(unread, bool):
            raise BadInput(
                f'"unread": "<unread>" takes a boolean, got {unread!r}',
                next='search {"t": "paper", "q": "…", "unread": "<true>"}',
            )
        if unread is not None and self.spec.kind != "paper":
            raise BadInput(
                f'"unread": "<unread>" is paper-only (kind={self.spec.kind!r}) — '
                "the read-paper pass leaves notes only on papers",
                next='drop "unread": "<unread>"',
            )
        from precis.handlers._numeric_ref import _parse_id_range, _parse_window_bound

        hits_id_lo, hits_id_hi = _parse_id_range(id_min, id_max, kind=self.spec.kind)
        if (
            unread is not None
            or ingested_after is not None
            or ingested_before is not None
        ):
            read_cohort = self._resolve_read_state_scope(
                unread=unread,
                ingested_after=_parse_window_bound(ingested_after, "ingested_after"),
                ingested_before=_parse_window_bound(ingested_before, "ingested_before"),
                id_min=hits_id_lo,
                id_max=hits_id_hi,
            )
            include_ref_ids = sorted(
                (set(include_ref_ids) & read_cohort)
                if include_ref_ids is not None
                else read_cohort
            )
        elif hits_id_lo is not None or hits_id_hi is not None:
            include_ref_ids = self._include_ids_in_range(
                include_ref_ids, id_lo=hits_id_lo, id_hi=hits_id_hi
            )
        normalized_tags = Tag.normalize_filter(tags, kind=self.spec.kind)
        resolved_exclude_ref_ids: set[int] = set(exclude_ref_ids or ())
        # gr312636: batched (one ``fetch_refs_by_ids``/``fetch_ref_ids_by_slugs``
        # for the whole list, per-item fallback only for a genuine miss) —
        # same shared resolver ``search()``'s single-kind path uses via
        # ``FusedBlockSearch`` (gr311339), reused here instead of a serial
        # per-entry ``_normalise_exclude_slug`` loop.
        # ``.dead_handles`` (gr340059) is dropped here: this structured
        # cross-kind fan-out path returns bare ``SearchHit``s, not a
        # rendered ``Response``, so there's no body to attach the notice
        # to — the single-kind ``search(kind='paper', ...)`` path
        # (``FusedBlockSearch`` below) is where it's surfaced.
        resolved_exclude_ref_ids |= resolve_exclude_paper_ids(
            exclude, store=self.store, kind=self.spec.kind
        )
        # query_vec= may be pre-supplied by the runtime cross-kind
        # dispatcher (computed once for all kinds), avoiding an
        # extra embed_one(q) per fanned-out kind.
        if (mode or "").strip().lower() == "lexical":
            query_vec = None
        elif query_vec is None:
            query_vec = embed_query(self.embedder, q)
        # Opt the title/meta card in (same as :meth:`search`) so a paper
        # is reachable by title in the cross-kind merge too, then dedup
        # so a body hit wins over its own card.
        triples = self.store.chunks.search_chunks(
            q=q,
            query_vec=query_vec,
            mode=mode,
            kind=self.spec.kind,
            tags=normalized_tags,
            limit=page_size,
            max_distance=SEMANTIC_DISTANCE_FLOOR,
            semantic_only_cut=True,
            exclude_ref_ids=sorted(resolved_exclude_ref_ids) or None,
            include_ref_ids=include_ref_ids,
            card_kinds=("card_combined",),
            exclude_tags=_junk_exclude(tags),
        )
        # gr614312: a single-leg mode='semantic' result scores in cosine
        # distance — convert to similarity NOW, so the ``float('inf')``
        # sentinel cap below (``max`` of the finite scores) and every
        # emitted ``SearchHit.score`` stay on the bigger-is-better
        # convention ``_merge_rrf``'s tie-break assumes.
        if scores_are_distances(mode, query_vec):
            triples = [(b, r, distance_as_similarity(s)) for b, r, s in triples]
        triples = _dedup_card_hits(triples)
        # Title introducer, as in :meth:`search`: FTS strips an exact-title
        # query ("attention is all you need") to 'attent' & 'need', so the
        # paper's card loses on ts_rank. Without this the console's paper
        # view and the cross-kind merge (both built on search_hits) buried
        # a paper the single-kind search ranks first. Same gate as the
        # single-kind path (no tag filter); an inclusion restriction skips
        # it, and excluded refs are dropped so exclude= paging holds.
        promoted: set[int] = set()
        if not normalized_tags and include_ref_ids is None:
            triples, _callouts, promoted = FusedBlockSearch(
                store=self.store, embedder=self.embedder, kind=self.spec.kind
            )._inject_title_matches(
                triples,
                q=q,
                kind=self.spec.kind,
                page_size=page_size,
                exclude_ref_ids=sorted(resolved_exclude_ref_ids),
            )
            if resolved_exclude_ref_ids:
                triples = [
                    t for t in triples if t[1].id not in resolved_exclude_ref_ids
                ]
            # The injector stamps promoted rows with a float('inf')
            # sentinel (a render cue for the single-kind table); a
            # SearchHit score feeds numeric tiebreaks, so cap it at the
            # best finite score — rank order already carries the promotion.
            finite = [s for _b, _r, s in triples if s != float("inf")]
            top = max(finite, default=1.0)
            triples = [(b, r, top if s == float("inf") else s) for b, r, s in triples]
        # Salience bump (block-level); no-op for dream-actor reads.
        self.store.chunks.bump_salience([block.id for block, _ref, _score in triples])
        hits = block_hits_to_search_hits(triples, kind=self.spec.kind)
        if promoted:
            # Pin the named paper so the cross-kind RRF merge keeps it on
            # top (see ``SearchHit.pinned``).
            hits = [
                dataclasses.replace(h, pinned=True) if h.ref_id in promoted else h
                for h in hits
            ]
        return hits

    # -- seven-verb surface --------------------------------------------------

    def _resolve_paper_slug(self, id: str | int) -> tuple[str, int]:
        """Coerce an agent-facing id to a (slug, ref_id) pair.

        Accepts a numeric ``ref_id`` (the web addresses papers by id,
        e.g. the triage queue's "Clear flag" → ``tag`` and the detail
        page's link ops), a slug, or a DOI. Slugs are never all-digits,
        so the numeric branch is unambiguous — and it must come first,
        because :func:`resolve_live_slug_ref` stringifies its id and
        would otherwise look ``"5822"`` up as a *cite_key* (a guaranteed
        miss that raised ``NotFound`` and silently no-op'd the web tag
        ops). Mirrors :meth:`_resolve_paper_ref_id`'s numeric path.

        Rejects chunk selectors and path views — link/tag ops live
        at the ref level only. Raises ``BadInput`` (selector
        present) or ``NotFound`` (slug unknown) so the caller can
        let those propagate.
        """
        return resolve_paper_slug(self.store, id, kind=self.spec.kind)

    def _resolve_paper_ref_id(self, id: str | int) -> int:
        """Resolve an id to a live paper ``ref_id``.

        Accepts a numeric ``ref_id`` (the web addresses papers by id),
        a slug, or a DOI — slugs are never all-digits, so the branch is
        unambiguous. Raises ``NotFound`` if missing / soft-deleted or
        the ref isn't a paper. Thin wrapper over
        :meth:`_resolve_paper_slug` (which owns the numeric/slug/DOI
        resolution) for callers that only need the id.
        """
        _slug, ref_id = self._resolve_paper_slug(id)
        return ref_id

    # ── glyph-damage correction records (gr724751) ─────────────────

    def _record_correction(self, *, id: str | int, spec: Any) -> Response:
        """``put(id=<paper>, args={'correction': {...}})`` — record one
        first-class correction of a glyph-damaged passage.

        Required: ``extracted_span`` (the damaged text, verbatim as
        extracted — it anchors the record), ``corrected_span``, ``tier``
        (``'human-read'`` | ``'inferred'`` | ``'confirmed-misprint'``).
        The two human tiers also require ``reader``, ``approved_by``,
        ``source_file`` and ``page``; ``confirmed-misprint`` also a
        ``note`` carrying the evidence. Optional: ``chunk`` (a ``pc`` handle
        advisory pointer), ``note``.
        The span must occur in a live body chunk — the anchor proof; the
        body text is never rewritten. A stored record renders under the
        passage on chunk reads and is honoured by the pin term check,
        the draft glyph-cite hint and the measure glyph_suspected flag.
        """
        ref = self._resolve_paper_ref(id)
        kind = self.spec.kind
        if not isinstance(spec, dict):
            raise BadInput(
                f"args['correction'] must be a dict, got {type(spec).__name__}",
                next='create {"path": "paper/put", "id": "<pa>", "correction": {"extracted_span": "…", "corrected_span": "…", "tier": "human-read"}}',
            )

        def _opt_str(key: str) -> str | None:
            val = spec.get(key)
            if val is None:
                return None
            text = mask_secrets(str(val)).strip()
            return text or None

        extracted = (_opt_str("extracted_span") or "").strip()
        corrected = (_opt_str("corrected_span") or "").strip()
        if not extracted or not corrected:
            raise BadInput(
                "args['correction'] requires non-empty 'extracted_span' "
                "and 'corrected_span'",
                next='create {"path": "paper/put", "id": "<pa>", "correction": {"extracted_span": "<damaged text as extracted>", "corrected_span": "<what it reads>", "tier": "human-read"}}',
            )
        if extracted == corrected:
            raise BadInput(
                "extracted_span and corrected_span are identical — a "
                "correction record needs an actual change; when the "
                "extraction is right and the print is wrong use "
                "tier='confirmed-misprint' with corrected_span = the "
                "evidence-backed true value (not the printed one)",
                next='create {"path": "paper/put", "id": "<pa>", "correction": {"extracted_span": "<as printed>", "corrected_span": "<the true value>", "tier": "confirmed-misprint", "reader": "<who>", "note": "<evidence>"}}',
            )
        tier = str(spec.get("tier") or "").strip()
        if tier not in TIERS:
            raise BadInput(
                f"args['correction']['tier'] must be one of {', '.join(TIERS)}; "
                f"got {tier!r}",
                options=list(TIERS),
                next='create {"path": "paper/put", "id": "<pa>", "correction": {"extracted_span": "…", "corrected_span": "…", "tier": "human-read", "reader": "<who read the PDF>"}}',
            )
        if spec.get("page") is None:
            # The span is matched on the recorded page only (gr724751): a
            # page-less record would correct a duplicate quote on any page.
            raise BadInput(
                "args['correction']['page'] is required — the span is "
                "corrected on that PDF page only",
                next=f"{
                    render_verb(
                        'put',
                        'paper',
                        id='<pa>',
                        correction={
                            'extracted_span': '<extracted_span>',
                            'corrected_span': '<corrected_span>',
                            'tier': tier,
                            'page': 4,
                        },
                    )
                }",
            )
        reader = _opt_str("reader")
        if tier in ("human-read", "confirmed-misprint") and not reader:
            raise BadInput(
                f"tier={tier!r} means a person read the PDF — name them: "
                "args['correction']['reader']",
                next=f"{
                    render_verb(
                        'put',
                        'paper',
                        id='<pa>',
                        correction={
                            'extracted_span': '<extracted_span>',
                            'corrected_span': '<corrected_span>',
                            'tier': tier,
                            'reader': '<who read the PDF>',
                        },
                    )
                }",
            )
        if tier in ("human-read", "confirmed-misprint"):
            missing = [
                name
                for name, val in (
                    ("approved_by", _opt_str("approved_by")),
                    ("source_file", _opt_str("source_file")),
                )
                if val is None
            ]
            if tier == "confirmed-misprint" and not _opt_str("note"):
                missing.append("note (the evidence)")
            if missing:
                raise BadInput(
                    f"tier={tier!r} needs its provenance: missing {', '.join(missing)}",
                    next=f"{
                        render_verb(
                            'put',
                            'paper',
                            id='<pa>',
                            correction={
                                'extracted_span': '<extracted_span>',
                                'corrected_span': '<corrected_span>',
                                'tier': tier,
                                'reader': '<who>',
                                'approved_by': '<who approved the restated sentence>',
                                'source_file': '<pdf>',
                                'page': 4,
                                **(
                                    {'note': '<evidence>'}
                                    if tier == 'confirmed-misprint'
                                    else {}
                                ),
                            },
                        )
                    }",
                )
        page = spec.get("page")
        if page is not None:
            try:
                page = int(page)
            except (TypeError, ValueError):
                raise BadInput(
                    f"args['correction']['page'] must be an integer, got {page!r}",
                    next=(
                        'create {"path": "paper/put", "id": "<pa>", '
                        '"correction": {"extracted_span": "<extracted_span>", '
                        '"corrected_span": "<corrected_span>", "tier": "<tier>", "page": 4}}'
                    ),
                ) from None
        chunk_id: int | None = None
        chunk_sel = spec.get("chunk")
        if chunk_sel is not None:
            parsed = handle_registry.parse(str(chunk_sel))
            if parsed is None or parsed[0] not in ("paper",) or not parsed[1]:
                raise BadInput(
                    f"args['correction']['chunk'] must be a pc chunk handle, "
                    f"got {chunk_sel!r}",
                    next=(
                        'create {"path": "paper/put", "id": "<pa>", '
                        '"correction": {"extracted_span": "<extracted_span>", '
                        '"corrected_span": "<corrected_span>", "tier": "<tier>", '
                        '"chunk": "pc<id>"}}'
                    ),
                )
            chunk_id = int(parsed[2])
        # The anchor proof: the extracted span must occur in a live body
        # chunk of THIS paper (whitespace-tolerant — extraction re-flows
        # text). The record then rides re-extraction by span, not handle.
        blocks = self.store.chunks.list_chunks_for_ref(ref.id)
        pages = self.store.corrections.chunk_pages(ref.id, [b.id for b in blocks])
        matching = [
            b
            for b in blocks
            if correction_matches(extracted, page, b.text, pages.get(b.id))
        ]
        if not matching:
            raise BadInput(
                f"extracted_span {extracted[:80]!r} occurs in no body chunk "
                f"of {kind} {_pa(ref)} at PDF page {page!r} — quote the damaged passage "
                "verbatim as extracted (whitespace may differ)",
                next=(
                    f"{render_verb('get', None, id=_pa(ref) + '~<ord>')} to re-read the passage, "
                    'then create {"path": "paper/put", "id": "<pa>", '
                    '"correction": {"extracted_span": "<extracted_span>", '
                    '"corrected_span": "<corrected_span>", "tier": "<tier>", "page": 4}}'
                ),
            )
        if chunk_id is not None and all(b.id != chunk_id for b in matching):
            raise BadInput(
                f"args['correction']['chunk'] pc{chunk_id} does not carry "
                "the extracted span on the recorded page",
                next="omit 'chunk' (the span is the anchor) or name one of "
                "the chunks that carry it: "
                + ", ".join(f"pc{b.id}" for b in matching[:3]),
            )
        correction = self.store.corrections.add(
            ref_id=ref.id,
            chunk_id=chunk_id,
            page=page,
            extracted_span=extracted,
            corrected_span=corrected,
            tier=tier,
            reader=reader,
            approved_by=_opt_str("approved_by"),
            source_file=_opt_str("source_file"),
            note=_opt_str("note"),
        )
        body = f"# correction cc{correction.id} on {_pa(ref)}\n\n" + (
            _render_correction_record(correction)
            + render_next_section(
                [
                    (
                        f"{render_verb('get', kind, id=str(_pa(ref)), view='corrections')}",
                        "list this paper's corrections",
                    )
                ]
            )
        )
        return Response(body=body)

    def _render_corrections_view(self, ref: Ref) -> Response:
        """``view='corrections'`` — every correction record on the paper,
        oldest first (gr724751)."""
        corrections = self.store.corrections.for_ref(ref.id)
        lines = [f"# {_pa(ref)} — corrections"]
        if not corrections:
            lines.append(
                f"no corrections — {render_verb('put', self.spec.kind, id=str(_pa(ref)), correction={'extracted_span': '…', 'corrected_span': '…', 'tier': 'human-read'})}"
                " records one"
            )
        for c in corrections:
            lines.append("")
            lines.append(_render_correction_record(c))
        return Response(body="\n".join(lines))

    # ── notes: the append-only comment timeline (gr521094) ─────────

    def _resolve_paper_ref(self, id: str | int) -> Ref:
        """The live ``Ref`` behind any paper id spelling (slug, numeric
        ref_id, DOI) — for the note doors that need ``ref.meta`` as well
        as the ``ref_id``."""
        _slug, ref_id = self._resolve_paper_slug(id)
        ref = self.store.get_ref(kind=self.spec.kind, id=ref_id)
        if ref is None:
            raise NotFound(
                f"{self.spec.kind} id={ref_id} not found",
                next=f"{render_verb('search', self.spec.kind, q='...')} to find existing",
            )
        return ref

    def _note_chunks(self, ref_id: int) -> list[ChunkRow]:
        """The ref's notes (``ord < 0`` band), ord-ordered = K-ordered."""
        return self.store.chunks.list_chunks_for_ref_by_kind(ref_id, _NOTE_KIND)

    def _append_note(self, *, id: str | int, text: str) -> Response:
        ref = self._resolve_paper_ref(id)
        return tl.append_comment(
            self.store,
            ref,
            kind=self.spec.kind,
            comment_kind=_NOTE_KIND,
            # Automated writers cannot rephrase a pasted secret away —
            # mask the same way the gripe comment path does.
            text=mask_secrets(text),
            lister=lambda: self._note_chunks(ref.id),
            number_of=_note_number,
            ord_for=_note_ord,
            # The embed/summarize workers claim by chunk_kind and
            # meta.no_index, not ord — belt for the ord<0 exclusion so a
            # note can never become an embedded/searchable body chunk.
            meta={"no_index": "true"},
        )

    def delete(
        self,
        *,
        id: str | int | None = None,
        args: dict[str, Any] | None = None,
        dry_run: bool = False,
        **_kw: Any,
    ) -> Response:
        """``delete(id=N, args={'comment': K[, 'restore': True]})`` hides
        (or restores) note K. The paper itself is never deleted this way
        — a phantom stub retires through
        ``edit(args={'retire': True})``."""
        kind = self.spec.kind
        if id is None:
            raise BadInput(
                f"{render_verb('delete', kind)} requires id=",
                next=f"{render_verb('delete', kind, id='<paper>', comment='<K>')}",
            )
        if args and "comment" in args:
            ref = self._resolve_paper_ref(id)
            # Body + notes: a K that names a body ord still hits the
            # timeline's "not a comment" refusal instead of a miss.
            chunks = self.store.chunks.list_chunks_for_ref(ref.id) + self._note_chunks(
                ref.id
            )
            return tl.delete_comment(
                self.store,
                ref,
                kind=kind,
                comment_kind=_NOTE_KIND,
                args=args,
                dry_run=dry_run,
                chunks=chunks,
                number_of=_note_number,
            )
        if args:
            raise BadInput(
                f"unknown delete args {sorted(args)!r}",
                next=f"{render_verb('delete', kind, id=id, comment='<K>')}",
            )
        raise BadInput(
            f"{kind} refs are not deletable through {kind}/delete",
            next=[
                f"retire a phantom stub: {render_verb('edit', kind, id=id, args={'retire': True, 'reason': '<why>'})}",
                f"hide a note: {render_verb('delete', kind, id=id, comment='<K>')}",
            ],
        )

    def _note_window(
        self, ref: Ref, notes: list[ChunkRow], args: dict[str, Any] | None
    ) -> _NoteWindow:
        """Validate ``args={'comment'|'comments'}`` into a window —
        :meth:`GripeHandler._comment_window`'s grammar on note numbers."""
        kind = self.spec.kind
        args = args or {}
        comment = args.get("comment")
        comments_sel = args.get("comments")
        if comment is not None and comments_sel is not None:
            raise BadInput(
                'pass "comment": "<K>" or "comments": "<K>", not both',
                next=(
                    f"{render_verb('get', kind, id=str(_pa(ref)), view='comments', comments=5)}"
                ),
            )
        numbers = sorted(_note_number(c) for c in notes)
        # gr573039: a bare ord list is not a callable ``next=`` (rule 2) —
        # the session re-issued the failing range get. The next is the
        # call that works: the full valid window, or the card when there
        # are no notes (gr551839's single-comment twin).
        span_next = (
            f"{render_verb('get', kind, id=str(_pa(ref)), view='comments', comments=f'{numbers[0]}-{numbers[-1]}')}"
            if numbers
            else f"{render_verb('get', kind, id=str(_pa(ref)))}"
        )
        if comment is not None:
            try:
                number = int(comment)
            except (TypeError, ValueError):
                raise BadInput(
                    f"args['comment'] must be a comment number, got {comment!r}",
                    next=span_next,
                ) from None
            if number not in numbers:
                raise BadInput(
                    f"{kind} {_pa(ref)} has no comment {number}"
                    + tl.valid_numbers_note(numbers),
                    next=span_next,
                )
            return _NoteWindow(only=number)
        if comments_sel is not None:
            text = str(comments_sel).strip()
            lo_s, sep, hi_s = text.partition("-")
            if sep and lo_s.isdigit() and (hi_s.isdigit() or hi_s == ""):
                lo, hi = int(lo_s), int(hi_s) if hi_s else None
                if lo < 1 or (hi is not None and hi < lo):
                    raise BadInput(
                        "args['comments'] range must be 'A-B' with "
                        f"1 <= A <= B, got {comments_sel!r}",
                        next=span_next,
                    )
                if not any(
                    lo <= _note_number(c) and (hi is None or _note_number(c) <= hi)
                    for c in notes
                ):
                    raise BadInput(
                        f"{kind} {_pa(ref)} has no comments in range {text!r}"
                        + tl.valid_numbers_note(numbers),
                        next=span_next,
                    )
                return _NoteWindow(lo=lo, hi=hi)
            try:
                count = int(text)
            except (TypeError, ValueError):
                raise BadInput(
                    f"args['comments'] must be a count or 'A-B' range, "
                    f"got {comments_sel!r}",
                    next=(
                        f"{render_verb('get', kind, id=str(_pa(ref)), view='comments', comments=5)}"
                    ),
                ) from None
            if count < 1:
                raise BadInput(
                    f"args['comments'] must be >= 1, got {count}",
                    next=(
                        f"{render_verb('get', kind, id=str(_pa(ref)), view='comments', comments=5)}"
                    ),
                )
            return _NoteWindow(last=count)
        return _NoteWindow()

    def _render_comments_view(
        self, ref: Ref, args: dict[str, Any] | None = None
    ) -> Response:
        """``view='comments'`` — the full note timeline, oldest first,
        hidden notes marked; selectable by
        ``args={'comment': K}`` / ``args={'comments': K|'A-B'}``."""
        notes = self._note_chunks(ref.id)
        w = self._note_window(ref, notes, args)
        section = tl.render_comment_view(
            ref,
            notes,
            kind=self.spec.kind,
            last=w.last,
            only=w.only,
            lo=w.lo,
            hi=w.hi,
            number_of=_note_number,
        )
        if not section:
            section = (
                "no comments — "
                f"{render_verb('put', self.spec.kind, id=str(_pa(ref)), text='...')} "
                "adds a note"
            )
        return Response(body=f"# {_pa(ref)} — comments\n\n{section}")

    def _edit_args(
        self, ref_id: int, args: dict[str, Any] | None, *, dry: bool
    ) -> list[str]:
        """Subclass hook: apply kind-specific ``edit(args=...)`` keys, return
        the change labels. Papers take none."""
        return []

    def _dep_ref_id_for_edit(self, id: str | int) -> int | None:
        """Best-effort ref_id for the pre-door dependants walk.

        Doors like retire/merge/redirect legitimately target tombstones
        and merge-alias spellings the live resolver refuses — the walk
        still wants that ref's rely-side page (a tombstone's dependants
        resolve fine). Only a spelling no ref answers yields ``None``;
        the door's own, more specific error then stands alone.
        """
        try:
            return self._resolve_paper_ref_id(id)
        except (BadInput, Gone, NotFound):
            pass
        try:
            if isinstance(id, int) or (isinstance(id, str) and id.strip().isdigit()):
                ref = self.store.fetch_refs_by_ids([int(id)], include_deleted=True).get(
                    int(id)
                )
                return (
                    ref.id if ref is not None and ref.kind == self.spec.kind else None
                )
            raw = _maybe_resolve_doi(self.store, str(id), kind=self.spec.kind)
            slug, _chunk_sel, _path_view, _s_win = _parse_paper_id(raw, self.spec.kind)
            ref = self.store.get_ref(kind=self.spec.kind, id=slug, include_deleted=True)
            return ref.id if ref is not None else None
        except (BadInput, Gone, NotFound):
            return None

    def _with_deps(
        self,
        ref_id: int | None,
        id_arg: str,
        resp: Response,
        *,
        dry: bool,
        page: DependantsPage | None = None,
    ) -> Response:
        """Append the dependants surface (gr626866) to an edit response:
        the ``## Dependants`` block on a dry-run preview, the one-line
        ``dependants:`` summary on a real ack. ``ref_id``/``page`` are
        pre-computed when the caller resolved before the write; a
        ``None`` ``ref_id`` (unresolvable spelling) returns ``resp``
        untouched."""
        if ref_id is None:
            return resp
        from dataclasses import replace

        from precis.handlers._dependants_view import (
            dependants_block,
            dependants_summary,
        )

        if dry:
            block = dependants_block(
                self.store,
                kind=self.spec.kind,
                ref_id=ref_id,
                id_arg=id_arg,
                page=page,
            )
            return replace(resp, body=f"{resp.body}\n\n{block}")
        line = dependants_summary(self.store, ref_id=ref_id, page=page)
        return replace(resp, body=f"{resp.body}\n{line}")

    def edit(  # type: ignore[override]
        self,
        *,
        id: str | int | list[str | int],
        title: str | None = None,
        year: int | None = None,
        authors: Any = None,
        abstract: str | None = None,
        doi: str | None = None,
        arxiv: str | None = None,
        journal: str | None = None,
        entry_type: str | None = None,
        booktitle: str | None = None,
        editors: Any = None,
        publisher: str | None = None,
        volume: str | int | float | None = None,
        issue: str | int | float | None = None,
        pages: str | int | float | None = None,
        url: str | int | float | None = None,
        supplement_of: str | None = None,
        dry_run: bool | str | None = None,
        args: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Response:
        """Repair a paper's bibliographic metadata.

        ``supplement_of=<parent slug | paN>`` instead declares this record
        the supplementary information (SI) of that paper
        (:meth:`_declare_supplement`); it takes no other field in the same
        call. ``args={'merge_into': <survivor>}`` folds this live ref into
        a confirmed duplicate's survivor (:meth:`_merge_duplicate_into`),
        taking ``args['reason']`` and no other field.
        ``args={'cite_key': '<newkey>', 'reason': '<why>'}`` re-keys a
        paper and relocates its stored PDF (:meth:`_rekey`).
        ``args={'drop_identifier': {'scheme': …, 'value': …}}`` removes
        exactly one ``ref_identifiers`` row — the surgical fix for a
        wrong id sitting next to correct ones
        (:meth:`_drop_identifier`);
        ``args={'move_identifier_to': {'scheme': …, 'value': …, 'to':
        <ref>}}`` re-homes one such row onto another live ref
        (:meth:`_move_identifier_to`);
        ``args={'clear': ['authors','year']}`` blanks a first-class
        bibliographic column no field spelling can express
        (:meth:`_clear_fields`); ``args={'pdf_pointer': '<sha>'}``
        re-points ``refs.pdf_sha256`` at another ``pdf_sha256``
        identifier the ref already carries — no body change, no
        re-extract (:meth:`_pdf_pointer`); ``args={'drop_body': True,
        'keep_pdf': True}`` drops the body but keeps the pdf attachment
        so the bodiless-heal re-extracts it (:meth:`_drop_body`);
        ``args={'reextract': True}`` is that kept drop plus the queued
        ``paper_reextract`` job in one call — the repair for a wrong
        *extraction* of the right file (:meth:`_reextract`).
        ``args={'clear_stamp': <key|[keys]>}`` removes allow-listed
        worker-retry stamps from ``refs.meta`` so the owning pass
        re-claims the paper on its next sweep
        (:meth:`_clear_worker_stamps`); alone among the ``args`` doors
        it accepts ``id=[...]`` — a cohort re-arm is one call.

        The operator / agent affordance for fixing parse errors — wrong
        DOI, missing authors, off-by-one year. Paper *bodies* stay
        import-only; this never touches block text. Only the fields
        passed are changed; a ``None`` / blank field is left as-is
        (the web form's "leave blank to keep" contract).

        ``authors`` accepts any tolerated shape (name strings — including
        the ``get(view='authors')``/web textarea grammar ``"Family,
        Given M. [0000-0002-1825-0097]"``, its bracketed ORCID iD parsed
        off by :func:`precis.utils.authors._strip_orcid_bracket` —
        ``{family, given}`` or ``{name}`` dicts) and is canonicalised via
        :func:`precis.utils.authors.normalize_authors` — a flat "Family,
        Given" string splits to ``{given, family}``; anything ambiguous
        or junk-flagged stays ``{"name"}`` or is dropped. This writes
        ``paper_authors.source='human'`` for changed or new rows (the
        ``_default_author_source`` mapping for this door) and — as long
        as at least one author survived normalisation — stamps
        ``human_verified_at`` (:meth:`Store.set_human_verified`), a
        human byline fix being exactly the kind of review that stamp
        exists to record.
        ``abstract`` / ``journal`` / ``entry_type`` merge into ``meta``
        (``entry_type`` validated against the Crossref vocabulary —
        :data:`_paper_format.ENTRY_TYPE_LABELS` plus the export map's
        remaining types — and stored lowercase, matching what
        :mod:`precis.ingest.paper_meta_enrich` writes); ``volume`` /
        ``issue`` / ``pages`` / ``url`` merge the same way, under the
        meta keys the exporters already read (``volume`` / ``number``
        for ``issue=`` / ``pages`` / ``url`` — the enricher's spelling,
        gr515469); ``booktitle`` / ``editors`` / ``publisher`` are the
        chapter/book fields (gr725252): ``booktitle=`` lands as
        ``meta.container_title``, ``publisher=`` as ``meta.publisher``
        and ``editors=`` (any tolerated authors shape, canonicalised
        like ``authors=``) as ``meta.editors`` — the keys the .bib and
        Word exporters read for an ``incollection`` entry, so a book
        chapter can carry its book; ``doi`` / ``arxiv`` replace this
        ref's alias
        via :meth:`Store.set_ref_identifier` — except ``doi=''`` /
        ``arxiv=''`` (an explicit *empty string*, not the omitted-field
        ``None`` default), which instead **clears** that identifier via
        :meth:`Store.clear_ref_identifier` (gr353804: a wrong DOI —
        e.g. an SI record stuck holding an unrelated paper's DOI —
        otherwise had no MCP-reachable door to remove). A manual ``journal`` /
        ``entry_type`` edit stamps no provenance key — unlike authors
        (``meta.authors_source``), nothing in the enrich pass tracks
        provenance for these two fields, so there's nothing to keep
        consistent with.

        ``dry_run=True`` (or ``'diff'`` / ``'full'``) previews the patch
        as ``field: old → new`` lines and writes nothing — inherited by
        cfp/datasheet (both ``PaperHandler`` subclasses).
        """
        dry_mode = normalize_dry_run(dry_run)
        raw_args = dict(args) if args else {}
        if "force" in raw_args and not _args_truthy(raw_args.get("retire")):
            raise BadInput(
                "force only modifies retire=True",
                next=f"{render_verb('edit', self.spec.kind, id=str(id), args={'retire': True, 'force': True, 'reason': '<why>'})}",
            )
        if "clear_stamp" in raw_args:
            if (
                any(k in raw_args for k in _EDIT_DOOR_ARGS)
                or supplement_of is not None
                or any(
                    v is not None
                    for v in (
                        title,
                        year,
                        authors,
                        abstract,
                        doi,
                        arxiv,
                        journal,
                        entry_type,
                        booktitle,
                        editors,
                        publisher,
                        volume,
                        issue,
                        pages,
                        url,
                    )
                )
            ):
                raise BadInput(
                    "clear_stamp= cannot be combined with other edit fields",
                    next="make the clear_stamp call alone, then edit the rest",
                )
            return self._clear_worker_stamps(
                id, raw_args["clear_stamp"], dry=bool(dry_mode)
            )
        if isinstance(id, list):
            raise BadInput(
                f"{render_verb('edit', self.spec.kind)} fields take one id= at a "
                "time, not a list",
                next=(
                    'one call per ref — only "clear_stamp": "<clear_stamp>" accepts id=[...]'
                ),
            )
        doors = [k for k in _EDIT_DOOR_ARGS if k in raw_args]
        if "keep_pdf" in raw_args and "drop_body" not in doors:
            # keep_pdf is a drop_body modifier — anywhere else it would
            # be silently ignored and the pdf dropped.
            raise BadInput(
                "args['keep_pdf'] only modifies the drop_body door",
                next=f"{render_verb('edit', self.spec.kind, id=str(id), args={'drop_body': True, 'keep_pdf': True, 'reason': '<why>'})}",
            )
        if "pdf_sha256" in raw_args and not {
            "drop_body",
            "reextract",
            "move_pdf_to",
        } & set(doors):
            # pdf_sha256 names the attachment a keep_pdf drop retains, a
            # reextract re-reads or a move_pdf_to re-homes — anywhere
            # else it is ignored.
            raise BadInput(
                "args['pdf_sha256'] only modifies the drop_body / reextract "
                "/ move_pdf_to doors",
                next=f"{render_verb('edit', self.spec.kind, id=str(id), args={'drop_body': True, 'keep_pdf': True, 'pdf_sha256': '<sha>', 'reason': '<why>'})}",
            )
        if doors:
            door = doors[0]
            if (
                len(doors) > 1
                or supplement_of is not None
                or any(
                    v is not None
                    for v in (
                        title,
                        year,
                        authors,
                        abstract,
                        doi,
                        arxiv,
                        journal,
                        entry_type,
                        booktitle,
                        editors,
                        publisher,
                        volume,
                        issue,
                        pages,
                        url,
                    )
                )
            ):
                raise BadInput(
                    f"{door}= cannot be combined with other edit fields",
                    next=f"make the {door} call alone, then edit the rest",
                )
            reason = str(raw_args.get("reason") or _kw.get("reason") or "").strip()
            # Resolve + walk before the door runs — a retire/merge leaves
            # the caller's spelling unresolvable and migrates the edges
            # the rely-side count reads (gr626866). Tombstone-tolerant:
            # the door owns the live-target refusals.
            dep_ref_id = self._dep_ref_id_for_edit(id)
            dep_page = (
                self.store.dependants(dep_ref_id, limit=10)
                if dep_ref_id is not None
                else None
            )
            resp: Response
            if door == "cite_key":
                resp = self._rekey(
                    id, raw_args["cite_key"], reason=reason, dry=bool(dry_mode)
                )
            elif door == "retire":
                resp = self._retire_stub(
                    id,
                    raw_args["retire"],
                    reason=reason,
                    dry=bool(dry_mode),
                    force=_args_truthy(raw_args.get("force")),
                )
            elif door == "redirect_to":
                resp = self._repoint_supersede(
                    id,
                    raw_args["redirect_to"],
                    reason=reason,
                    dry=bool(dry_mode),
                )
            elif door == "merge_into":
                resp = self._merge_duplicate_into(
                    id,
                    raw_args["merge_into"],
                    reason=reason,
                    dry=bool(dry_mode),
                    confirm_chunk_pins=_args_truthy(raw_args.get("confirm_chunk_pins")),
                )
            elif door == "drop_body":
                keep_raw = raw_args.get("keep_pdf")
                keep_pdf = (
                    str(keep_raw).strip().lower() not in ("false", "0", "no", "")
                    if keep_raw is not None
                    else False
                )
                if raw_args.get("pdf_sha256") is not None and not keep_pdf:
                    raise BadInput(
                        "args['pdf_sha256'] names the attachment a keep_pdf "
                        "drop retains — it needs args['keep_pdf']: True",
                        next=f"{render_verb('edit', self.spec.kind, id=str(id), args={'drop_body': True, 'keep_pdf': True, 'pdf_sha256': str(raw_args['pdf_sha256']), 'reason': '<why>'})}",
                    )
                resp = self._drop_body(
                    id,
                    reason=reason,
                    dry=bool(dry_mode),
                    keep_pdf=keep_pdf,
                    pdf_sha256=raw_args.get("pdf_sha256"),
                )
            elif door == "reextract":
                resp = self._reextract(
                    id,
                    reason=reason,
                    dry=bool(dry_mode),
                    pdf_sha256=raw_args.get("pdf_sha256"),
                )
            elif door == "move_body_to":
                resp = self._move_body_to(
                    id,
                    raw_args["move_body_to"],
                    reason=reason,
                    dry=bool(dry_mode),
                )
            elif door == "move_pdf_to":
                resp = self._move_pdf_to(
                    id,
                    raw_args["move_pdf_to"],
                    reason=reason,
                    dry=bool(dry_mode),
                    pdf_sha256=raw_args.get("pdf_sha256"),
                )
            elif door == "attach_pdf":
                resp = self._attach_pdf(
                    id,
                    raw_args["attach_pdf"],
                    reason=reason,
                    dry=bool(dry_mode),
                )
            elif door == "pdf_pointer":
                resp = self._pdf_pointer(
                    id,
                    raw_args["pdf_pointer"],
                    reason=reason,
                    dry=bool(dry_mode),
                )
            elif door == "split_body":
                resp = self._split_body(
                    id,
                    raw_args["split_body"],
                    reason=reason,
                    dry=bool(dry_mode),
                )
            elif door == "convert_to":
                resp = self._convert_to(
                    id,
                    raw_args["convert_to"],
                    subtype=raw_args.get("subtype"),
                    reason=reason,
                    dry=bool(dry_mode),
                )
            elif door == "drop_identifier":
                resp = self._drop_identifier(
                    id,
                    raw_args["drop_identifier"],
                    reason=reason,
                    dry=bool(dry_mode),
                )
            elif door == "move_identifier_to":
                resp = self._move_identifier_to(
                    id,
                    raw_args["move_identifier_to"],
                    reason=reason,
                    dry=bool(dry_mode),
                )
            elif door == "clear":
                resp = self._clear_fields(
                    id,
                    raw_args["clear"],
                    reason=reason,
                    dry=bool(dry_mode),
                )
            else:
                resp = self._clear_abstract(id, reason=reason, dry=bool(dry_mode))
            return self._with_deps(
                dep_ref_id, str(id), resp, dry=bool(dry_mode), page=dep_page
            )
        ref_id = self._resolve_paper_ref_id(id)
        # gr514995: an explicit blank abstract used to be a silent no-op
        # (a *wrong* abstract had no removal door). Blank means "keep"
        # for every other field, so rather than overload it the caller
        # gets pointed at the clear door; the web form never sends empty
        # fields, so nothing that used to work changes.
        if abstract is not None and not (
            isinstance(abstract, str) and abstract.strip()
        ):
            raise BadInput(
                "abstract=<blank> does not clear the abstract — blank "
                "fields keep the stored value",
                next=f"{render_verb('edit', self.spec.kind, id=str(handle_registry.format_handle(self.spec.kind, ref_id)), args={'clear_abstract': True, 'reason': '<why>'})}",
            )
        # gr548255: same blank-is-keep rule for the byline — an explicit
        # empty ``authors=[]``/``''`` used to fall through to the generic
        # "needs at least one field" refusal, so a converted datasheet
        # stuck holding the wrong paper's authors had no removal door.
        if authors is not None and not authors:
            raise BadInput(
                "authors=<empty> does not clear the byline — blank "
                "fields keep the stored value",
                next=f"{render_verb('edit', self.spec.kind, id=str(handle_registry.format_handle(self.spec.kind, ref_id)), args={'clear': ['authors'], 'reason': '<why>'})}",
            )
        # Same blank-is-keep rule for the chapter editors list (gr725252):
        # an explicit empty editors= is a refusal, not a silent no-op.
        if editors is not None and not editors:
            raise BadInput(
                "editors=<empty> does not clear the editors list — blank "
                "fields keep the stored value",
                next="omit editors= to leave the list, or pass the "
                "corrected 'Family, Given' names",
            )
        new_editors = normalize_authors(editors) if editors else None
        if editors and not new_editors:
            raise BadInput(
                "editors= contains no usable editor names (each entry was "
                "junk-guarded: an email, a heading, an over-long string)",
                next="pass names as 'Family, Given M.' lines or "
                "{given, family} dicts; omit editors= to leave the list",
            )
        extra_changes = self._edit_args(ref_id, args, dry=bool(dry_mode))
        if supplement_of is not None and str(supplement_of).strip():
            if any(
                v is not None
                for v in (
                    title,
                    year,
                    authors,
                    abstract,
                    doi,
                    arxiv,
                    journal,
                    entry_type,
                    booktitle,
                    editors,
                    publisher,
                )
            ) or any(v is not None for v in (volume, issue, pages, url)):
                raise BadInput(
                    "supplement_of= cannot be combined with other edit fields",
                    next="make the supplement_of= call alone, then edit the rest",
                )
            return self._with_deps(
                ref_id,
                str(id),
                self._declare_supplement(
                    ref_id, str(supplement_of).strip(), dry=bool(dry_mode)
                ),
                dry=bool(dry_mode),
            )
        new_title = title.strip() if isinstance(title, str) and title.strip() else None
        new_authors = normalize_authors(authors) if authors else None
        if authors and not new_authors:
            # An all-junk list must not reach the store: ``[]`` is a real
            # write there (wipes every paper_authors row + the jsonb).
            raise BadInput(
                "authors= contains no usable author names (each entry was "
                "junk-guarded: an email, a heading, an over-long string)",
                next="pass names as 'Family, Given M. [orcid]' lines or "
                "{given, family} dicts; omit authors= to leave the byline",
            )
        meta_patch: dict[str, Any] = {}
        if isinstance(abstract, str) and abstract.strip():
            meta_patch["abstract"] = abstract.strip()
        if isinstance(journal, str) and journal.strip():
            meta_patch["journal"] = journal.strip()
        if isinstance(booktitle, str) and booktitle.strip():
            # The chapter's *book* title, under the key the exporters
            # read (gr725252) — distinct from journal=, which stays the
            # series/venue name.
            meta_patch["container_title"] = booktitle.strip()
        if isinstance(publisher, str) and publisher.strip():
            meta_patch["publisher"] = publisher.strip()
        if new_editors:
            meta_patch["editors"] = new_editors
        if entry_type is not None:
            et = str(entry_type).strip().lower()
            if et:
                if et not in ENTRY_TYPE_VOCAB:
                    raise BadInput(
                        f"entry_type={entry_type!r} is not a Crossref type; "
                        "accepted values are listed below",
                        options=sorted(ENTRY_TYPE_VOCAB),
                        next="edit again with a value from the list",
                    )
                meta_patch["entry_type"] = et
        # Bibliographic locators (gr515469): the meta keys the enricher
        # and the exporters read — Crossref ``issue`` lands as
        # ``meta.number`` (paper_meta_enrich's spelling). Scalars coerce
        # to str (an ``args={'volume': 12}`` int); a compound value is
        # refused rather than dropped silently.
        for kwarg_name, value, meta_key in (
            ("volume", volume, "volume"),
            ("issue", issue, "number"),
            ("pages", pages, "pages"),
            ("url", url, "url"),
        ):
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                raise BadInput(
                    f"{kwarg_name}= takes a string or a number, not "
                    f"{type(value).__name__}",
                    next=f"edit again with {kwarg_name}='<value>'",
                )
            sval = str(value).strip()
            if sval:
                meta_patch[meta_key] = sval
        has_doi = bool(doi and str(doi).strip())
        has_arxiv = bool(arxiv and str(arxiv).strip())
        # gr353804: '' (explicit empty string) means "clear this
        # identifier"; None / omitted means "leave it alone" — the same
        # "blank = keep existing" contract the docstring already
        # promises for every other field, except here blank is
        # overloaded: the *string* '' is the one blank value that DOES
        # act (as a clear), while None stays inert. `doi.strip()`
        # deliberately reads on a non-None value only, so a caller who
        # explicitly passes doi=None (the default) never trips this.
        doi_clear = doi is not None and not str(doi).strip()
        arxiv_clear = arxiv is not None and not str(arxiv).strip()
        if (
            new_title is None
            and year is None
            and not new_authors
            and not meta_patch
            and not has_doi
            and not has_arxiv
            and not doi_clear
            and not arxiv_clear
        ):
            if extra_changes:
                return self._with_deps(
                    ref_id,
                    str(id),
                    Response(
                        body=f"updated {self.spec.kind} id={ref_id}: "
                        f"{', '.join(extra_changes)}."
                    ),
                    dry=bool(dry_mode),
                )
            raise BadInput(
                f"{render_verb('edit', self.spec.kind)} needs at least one field to change",
                next=(
                    f"{render_verb('edit', self.spec.kind, id='<slug|id>', authors=[], year=2024)}"
                ),
            )
        if dry_mode:
            return self._with_deps(
                ref_id,
                str(id),
                self._render_paper_dry_run(
                    ref_id,
                    new_title=new_title,
                    year=year,
                    new_authors=new_authors,
                    new_editors=new_editors,
                    meta_patch=meta_patch,
                    doi=doi if has_doi else None,
                    arxiv=arxiv if has_arxiv else None,
                    doi_clear=doi_clear,
                    arxiv_clear=arxiv_clear,
                ),
                dry=True,
            )
        changed: list[str] = []
        identity_warnings = (
            self._article_identity_warnings(
                ref_id, title=new_title, doi=str(doi).strip() if has_doi else None
            )
            if self.spec.kind == "paper" and (new_title is not None or has_doi)
            else []
        )
        doi_edit_check: tuple[str, str] | None = None
        with self.store.tx() as conn:
            updated = self.store.update_paper_fields(
                ref_id,
                title=new_title,
                year=year,
                authors=new_authors,
                meta_patch=meta_patch or None,
                source="edit",
                conn=conn,
            )
            if new_authors:
                # A human byline correction (source='human', see
                # ``_default_author_source``) also signs off the paper's
                # metadata as reviewed — the same stamp the web Meta
                # tab's "Mark reviewed" toggle sets
                # (``precis_web/routes/papers.py::reviewed``), so a
                # deliberate author fix doesn't leave the paper looking
                # unreviewed. Not double-stamped: nothing else on this
                # write path touches ``human_verified_at``.
                self.store.set_human_verified(ref_id, by="agent", conn=conn)
            for scheme, value, clear in (
                ("doi", doi, doi_clear),
                ("arxiv", arxiv, arxiv_clear),
            ):
                if value and str(value).strip():
                    if self.store.set_ref_identifier(
                        ref_id, scheme, str(value), source="edit", conn=conn
                    ):
                        changed.append(scheme)
                elif clear and self.store.clear_ref_identifier(
                    ref_id, scheme, source="edit", conn=conn
                ):
                    # A no-op clear (nothing to remove) deliberately
                    # doesn't land here — "no change" is the honest
                    # response, not a false "cleared" claim (gr353804
                    # ask: "a clean no-op message" for the nothing-to-
                    # clear case).
                    changed.append(f"{scheme} cleared")
            if "doi" in changed and updated.title and updated.title.strip():
                # Just capture inputs here — the Crossref round-trip in
                # _doi_edit_warning happens after commit (below), never
                # inside the tx (see its docstring).
                doi_edit_check = (str(doi).strip(), updated.title)
            # Rewrite the derived search cards so an edit actually changes
            # what title/author/abstract search matches against — otherwise
            # the card_* chunks keep the stale (pre-edit) text. Uses the
            # *merged* post-update values (COALESCE means an unchanged field
            # still returns its current value), so e.g. a title-only edit
            # still rebuilds card_combined from the live authors + abstract.
            if new_title is not None or new_authors or meta_patch:
                meta = updated.meta or {}
                abstract_val = meta.get("abstract", "")
                kw = meta.get("keywords", [])
                rewrite_cards(
                    conn,
                    ref_id,
                    title=updated.title or "",
                    author_names=_shared_author_names(updated.authors),
                    abstract=abstract_val if isinstance(abstract_val, str) else "",
                    keywords=list(kw) if isinstance(kw, list) else [],
                )
        if new_title is not None:
            changed.append("title")
        if year is not None:
            changed.append("year")
        if new_authors:
            changed.append(f"authors({len(new_authors)})")
        changed.extend(meta_patch.keys())
        changed.extend(extra_changes)
        reminted = None
        if new_authors or year is not None:
            # A byline/year repair can retire a junk-mint cite_key
            # (gr521515): when the paper's current key is
            # anon*/user*/the*-shaped and the new metadata mints a real
            # one, re-mint it — the old key stays resolvable as a
            # cite_key_alias redirect. Runs post-commit so rekey's own
            # transaction and PDF move see the write above — under the
            # same REKEY_DEADLINE_S bound the explicit rekey door uses:
            # the corpus-mount probes inside must not hang the request.
            from precis.store.paper_rekey import (
                REKEY_DEADLINE_S,
                remint_junk_cite_key,
            )
            from precis.utils.deadline import DeadlineExceeded, call_with_deadline

            try:
                reminted = call_with_deadline(
                    lambda: remint_junk_cite_key(
                        self.store, ref_id, source="auto-remint"
                    ),
                    deadline_s=REKEY_DEADLINE_S,
                    label="remint_junk_cite_key",
                )
            except DeadlineExceeded:
                # The abandoned thread may still finish the rekey; the
                # junk-key sweep catches whatever it leaves behind.
                log.warning(
                    "edit: auto-remint of ref %d exceeded %.0fs",
                    ref_id,
                    REKEY_DEADLINE_S,
                )
        changed_str = ", ".join(changed) if changed else "no change"
        body = f"updated {self.spec.kind} id={ref_id}: {changed_str}."
        if identity_warnings:
            body += "\n" + "\n".join(identity_warnings)
        if reminted:
            body += f" cite_key re-minted — {reminted}"
        if doi_edit_check is not None:
            # Runs after the tx above has committed — see
            # _doi_edit_warning's docstring for why.
            doi_value, current_title = doi_edit_check
            doi_warning = self._doi_edit_warning(
                ref_id, doi=doi_value, current_title=current_title
            )
            if doi_warning:
                body = f"{body}\n{doi_warning}"
        return self._with_deps(ref_id, str(id), Response(body=body), dry=False)

    def _clear_worker_stamps(
        self,
        id: str | int | list[str | int] | None,
        stamps: Any,
        *,
        dry: bool,
    ) -> Response:
        """``edit(args={'clear_stamp': ...})`` — remove allow-listed
        worker-retry stamps from ``refs.meta`` so the owning pass
        re-claims the ref on its next sweep (gr514347 — previously raw
        ``meta - key`` prod SQL, an op no operator agent may run).

        The allow-list lives in :mod:`precis.workers.retry_stamps`: each
        clearable key is registered beside the worker that writes it,
        and any other meta key is refused naming the allowed set —
        there is deliberately no generic meta-delete door. ``id=`` takes
        one ref (slug / ``pa<id>`` / ref_id / DOI) or a list of them, so
        a cohort re-arm is one call. ``dry`` reports what would clear
        without writing."""
        from precis.workers.retry_stamps import clearable_stamps

        if isinstance(stamps, str):
            keys = [stamps]
        elif isinstance(stamps, (list, tuple)):
            keys = list(stamps)
        else:
            keys = []
        allowed = clearable_stamps()
        bad = [k for k in keys if not isinstance(k, str) or k not in allowed]
        if bad or not keys:
            raise BadInput(
                "args['clear_stamp'] wants allow-listed worker-retry meta "
                f"keys; got {bad if bad else stamps!r}",
                options=sorted(allowed),
                next=(
                    f"{render_verb('edit', self.spec.kind, id='<ref>', clear_stamp='s2_enriched_at')}"
                ),
            )
        if id is None:
            raise BadInput(
                "clear_stamp needs id= — one ref or a list of them",
                next=(
                    f"{render_verb('edit', self.spec.kind, id=['<ref>'], clear_stamp='s2_enriched_at')}"
                ),
            )
        ids = list(id) if isinstance(id, list) else [id]
        if not ids:
            raise BadInput(
                "id=[] is empty — pass at least one ref",
                next=f"{render_verb('edit', self.spec.kind, id=['<ref>'], clear_stamp='s2_enriched_at')}",
            )
        ref_ids = [self._resolve_paper_ref_id(i) for i in ids]
        if dry:
            live = self.store.fetch_refs_by_ids(ref_ids, include_deleted=False)
            cleared: dict[int, list[str]] = {}
            for rid in ref_ids:
                ref = live.get(rid)
                meta = (ref.meta if ref is not None else None) or {}
                cleared[rid] = [k for k in keys if k in meta]
        else:
            cleared = {}
            with self.store.tx() as conn:
                for rid in ref_ids:
                    cleared[rid] = self.store.clear_ref_meta_keys(
                        rid, keys, source="edit", conn=conn
                    )
        verb = "would clear" if dry else "cleared"
        parts = [
            f"{key} ({allowed[key]}): "
            f"{sum(1 for rid in ref_ids if key in cleared[rid])} {verb}, "
            f"{sum(1 for rid in ref_ids if key not in cleared[rid])} already clear"
            for key in keys
        ]
        prefix = "DRY RUN (nothing written) — " if dry else ""
        return Response(
            body=(
                f"{prefix}clear_stamp on {len(ref_ids)} "
                f"{self.spec.kind} ref(s): " + "; ".join(parts) + "."
            )
        )

    def _resolve_ref_incl_retired(self, id: str | int) -> Ref | None:
        """Resolve a paper address to its ref WITHOUT the liveness filter.

        The redirect door addresses the retired tombstone itself — the
        thing every other path transparently follows to the survivor.
        Accepts a ``pa<id>`` handle, a bare ref_id / digits, or a slug.
        A merged loser's cite_key no longer sits on the tombstone — the
        gr524022 fold re-homes it to the survivor as a ``cite_key_alias``
        redirect — so a slug resolves to the LIVE survivor while
        ``pa<loser-id>`` still addresses the tombstone itself. ``None``
        for an unresolvable or foreign-kind id; the caller names the
        failure.
        """
        kind = self.spec.kind
        ref_id: int | None = None
        if isinstance(id, int):
            ref_id = id
        else:
            slug, sel, path_view, _s_win = _parse_paper_id(str(id).strip(), kind)
            reject_chunk_or_path_view(
                kind=kind, slug=slug, sel=sel, path_view=path_view
            )
            parsed = handle_registry.parse(slug)
            if parsed is not None and not parsed[1] and parsed[0] == kind:
                ref_id = parsed[2]
            elif slug.isdigit():
                ref_id = int(slug)
            else:
                # A cite_key can spell like another kind's handle —
                # ``dr00`` minted off a ``"(Dr)"`` byline parses as a
                # ``dr`` (draft) handle (gr524004) — so a foreign-kind
                # handle shape falls through to the slug lookup instead
                # of refusing the paper's own key. A genuine foreign
                # handle simply misses the slug lookup the same way.
                return self.store.get_ref(kind=kind, id=slug, include_deleted=True)
        ref = self.store.fetch_refs_by_ids([ref_id], include_deleted=True).get(ref_id)
        if ref is None or ref.kind != kind:
            return None
        return ref

    def _resolve_door_subject(self, id: str | int, *, door: str) -> Ref | None:
        """Resolve a destructive door's subject ref; refuse a merge alias.

        When ``id`` is a slug that resolves to a live ref ONLY through a
        ``cite_key_alias`` a merge re-homed from its loser (gr524022 —
        the loser's old key kept as a redirect on the survivor), a
        destructive door (``retire`` / ``merge_into`` / ``redirect_to``)
        taking that address would silently land on the SURVIVOR while the
        caller likely meant the loser the key belongs to. Refuse with a
        ``next=`` naming the same call by explicit ``pa<id>`` plus
        ``garden restore`` for the caller who meant the loser. Detection
        uses the loser's ``meta.rehomed_cite_keys`` /
        ``meta.rehomed_cite_key_aliases`` markers — a survivor-owned
        alias (e.g. a rekey-displaced key) is NOT refused.
        Read doors (``get``, ``\\cite``) keep resolving aliases to the
        survivor."""
        ref = self._resolve_ref_incl_retired(id)
        if ref is None or ref.retired_at is not None or isinstance(id, int):
            return ref
        kind = self.spec.kind
        slug, sel, path_view, _s_win = _parse_paper_id(str(id).strip(), kind)
        if sel is not None or path_view is not None:
            return ref
        parsed = handle_registry.parse(slug)
        if (
            parsed is not None and not parsed[1] and parsed[0] == kind
        ) or slug.isdigit():
            # A same-kind record handle or a bare ref_id can't be a
            # recorded merge alias. A FOREIGN-kind handle shape still
            # falls through: a cite_key can spell like another kind's
            # handle ('dr00' minted off a "(Dr)" byline parses as a
            # draft handle, gr524004) — the alias check below decides.
            return ref
        with self.store.pool.connection() as conn:
            row = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM ref_identifiers "
                "               WHERE ref_id = %s AND id_kind = 'cite_key' "
                "                 AND id_value = %s), "
                "      (SELECT ref_id FROM refs "
                "       WHERE retired_at IS NOT NULL AND kind = %s "
                "         AND (meta->'rehomed_cite_keys' ? %s "
                "              OR meta->'rehomed_cite_key_aliases' ? %s) "
                "       ORDER BY COALESCE(meta->'rehomed_cite_keys' "
                "                ? %s, false) DESC, "
                "                retired_at DESC, ref_id "
                "       LIMIT 1)",
                (ref.id, slug, kind, slug, slug, slug),
            ).fetchone()
        # Resolved through a live cite_key on this ref — not an alias.
        if row is None or row[0] or row[1] is None:
            return ref
        survivor_h = _pa(ref)
        loser_h = handle_registry.format_handle(kind, int(row[1]))
        raise BadInput(
            f"{slug!r} is a merged alias of {survivor_h} — a loser's old "
            "key that only redirects to the survivor; destructive doors "
            "don't take it",
            next=(
                f"run the door by explicit id: "
                f"{render_verb('edit', kind, id=survivor_h, args={door: '<value>', 'reason': '<why>'})}; "
                f"if you meant the merged loser {loser_h}, restore it first: "
                f"precis garden restore {loser_h} --reason '<why>'"
            ),
        )

    def _repoint_supersede(
        self, id: str | int, target: Any, *, reason: str, dry: bool
    ) -> Response:
        """``edit(args={'redirect_to': <live paper>})`` — re-point a
        retired/merged ref's supersede redirect at a different survivor.

        A dedup merge leaves the loser retired with
        ``meta.superseded_by=<survivor>`` and a ``survivor -supersedes->
        loser`` edge; handles and link targets follow that pointer
        transparently. When the merge picked the *wrong* survivor
        (gr501446: pa42495/42497/42498) the pointer itself was
        unreachable — every handle resolves through to the survivor
        before a handler sees it. This door moves both halves in one
        transaction and logs a ``redirect_repointed`` ref_event carrying
        old target, new target and ``reason`` — undo is the same call
        aimed back at the old target.

        Refuses (each with a ``next=``): a live source (a plain ``retire``
        or a merge tombstone is what the door operates on), a target that
        isn't live (missing, itself merged, or deleted), a target whose
        supersede chain leads back to the source (a cycle the
        reader-side follow would hang on), and a missing ``reason``.

        A retired source carrying NO ``meta.superseded_by`` — the
        half-tombstone the pre-gr524021 web ``merge_refs`` fold left —
        is accepted as a repair: the caller names the survivor and the
        door stamps the pointer the fold never wrote.
        """
        kind = self.spec.kind
        src = self._resolve_door_subject(id, door="redirect_to")
        if src is None:
            raise NotFound(
                f"{kind} id={id!r} resolves to no ref (live or retired)",
                next=f"{render_verb('search', kind, q='...')} to find the ref",
            )
        src_h = _pa(src)
        if src.retired_at is None:
            raise BadInput(
                f"{src_h} is live — redirect_to re-points a retired/merged "
                "ref's supersede pointer only",
                next=f"folding a live duplicate is a different door: "
                f"{render_verb('edit', kind, id=str(src_h), args={'merge_into': 'pa<M>', 'reason': '<why>'})}",
            )
        try:
            old_id = int(str((src.meta or {}).get("superseded_by")))
        except (TypeError, ValueError):
            old_id = -1
        # gr524021: a half-tombstone — retired by the old web ``merge_refs``
        # fold, which stamped no pointer — carries ``old_id < 0`` too. The
        # door accepts it as a repair: the caller names the survivor and
        # this call stamps the pointer the fold never wrote (a supersedes
        # edge + ``meta.superseded_by``), so the dead ref's handles start
        # resolving instead of ``NotFound``-ing.
        half_tombstone = old_id < 0
        if half_tombstone:
            # Only a *zero-identifier* tombstone is the fold's signature
            # (find_half_tombstones): a plain retire keeps its identifiers
            # and is a delete, not a merge to repair.
            from precis.ingest.dedup import find_half_tombstones

            if src.id not in find_half_tombstones(self.store, kind=kind, ref_id=src.id):
                raise BadInput(
                    f"{src_h} is retired with no meta.superseded_by — a plain "
                    "delete, not a merge fold",
                    next=f"un-retire instead: {render_verb('edit', kind, id=str(src_h), args={'retire': False, 'reason': '<why>'})}",
                )
        if not reason:
            raise BadInput(
                "args['redirect_to'] needs args['reason'] — the "
                "redirect_repointed ref_event carries it",
                next=f"{render_verb('edit', kind, id=str(src_h), args={'redirect_to': 'pa<M>', 'reason': '<why>'})}",
            )
        tgt_raw = "" if target is None else str(target).strip()
        tgt = self._resolve_ref_incl_retired(tgt_raw) if tgt_raw else None
        if tgt is None:
            raise BadInput(
                f"redirect_to={tgt_raw!r} resolves to no {kind} ref",
                next=f"{render_verb('search', kind, q='...')} for the live "
                "target's pa<id> or slug",
            )
        tgt_h = _pa(tgt)
        if tgt.id == src.id:
            raise BadInput(
                "redirect_to names the record itself",
                next="pass the live paper this stub should resolve to",
            )
        if tgt.retired_at is not None:
            chain_end = self.store.follow_supersede(tgt.id)
            if chain_end is not None:
                end_h = handle_registry.format_handle(tgt.kind, chain_end)
                raise BadInput(
                    f"{tgt_h} is itself merged into {end_h} — a redirect "
                    "must end on a live ref",
                    next=f"{render_verb('edit', kind, id=str(src_h), args={'redirect_to': str(end_h), 'reason': str(reason)})}",
                )
            raise BadInput(
                f"{tgt_h} is deleted (retired, no survivor) — a redirect "
                "must end on a live ref",
                next=f"{render_verb('search', kind, q='...')} for a live target",
            )
        with self.store.pool.connection() as conn:
            cycles = _supersede_chain_reaches(conn, tgt.id, src.id)
        if cycles:
            raise BadInput(
                f"redirect_to {tgt_h} would cycle: its superseded_by "
                f"chain leads back to {src_h}",
                next="pick a live target whose supersede chain does not "
                "pass through this stub",
            )
        old_h = (
            handle_registry.format_handle(kind, old_id) if not half_tombstone else ""
        )
        if not half_tombstone and tgt.id == old_id:
            return Response(body=f"no change: {src_h} already redirects to {tgt_h}.")
        if dry:
            verb = "stamp a missing redirect on" if half_tombstone else "re-point"
            return Response(
                body=(
                    f"DRY RUN (no write) - would {verb} {src_h}: "
                    f"superseded_by {old_h or '—'} -> {tgt_h}, the supersedes "
                    "edge moved and a redirect_repointed ref_event logged."
                )
            )
        with self.store.tx() as conn:
            removed = (
                self.store.remove_link(
                    src_ref_id=old_id,
                    dst_ref_id=src.id,
                    relation="supersedes",
                    conn=conn,
                )
                if not half_tombstone
                else False
            )
            self.store.add_link(
                src_ref_id=tgt.id,
                dst_ref_id=src.id,
                relation="supersedes",
                set_by="agent",
                conn=conn,
            )
            self.store.stamp_ref_meta(src.id, {"superseded_by": tgt.id}, conn=conn)
            self.store.append_event(
                src.id,
                source="edit",
                event="redirect_repointed",
                payload={
                    "old_survivor": None if half_tombstone else old_id,
                    "new_survivor": tgt.id,
                    "reason": reason,
                    **({"repaired_half_tombstone": True} if half_tombstone else {}),
                },
                conn=conn,
            )
        edge_note = (
            "supersedes edge moved"
            if removed
            else "no old supersedes edge found; new one added"
        )
        verb = "redirect stamped" if half_tombstone else "re-pointed"
        if half_tombstone:
            # A repair has no old pointer to aim back at — undo is
            # re-retiring without one (garden restore clears it).
            undo = (
                f"Undo: re-retire {src_h} without a pointer — precis "
                f"garden restore {src_h} clears it, then "
                f"{render_verb('edit', kind, id=str(src_h), args={'retire': True, 'reason': '<why>'})}"
            )
        else:
            undo = f"Undo: {render_verb('edit', kind, id=str(src_h), args={'redirect_to': str(old_h), 'reason': '<why>'})}"
        return Response(
            body=(
                f"{verb} {src_h}: superseded_by {old_h or '—'} -> {tgt_h} "
                f"({edge_note}; ref_event 'redirect_repointed' logged). {undo}"
            )
        )

    def _merge_duplicate_into(
        self,
        id: str | int,
        target: Any,
        *,
        reason: str,
        dry: bool,
        confirm_chunk_pins: bool = False,
    ) -> Response:
        """``edit(args={'merge_into': <live paper>})`` — fold this live
        ref into the named survivor (gr509659).

        The single-pair door for a duplicate the caller has already
        confirmed (a stub a user dropped a PDF for, a reconcile-missed
        twin): it wraps :func:`precis.ingest.dedup.merge_duplicate`, which
        migrates external identifiers, links and bib holds to the
        survivor, moves the body/PDF when the survivor lacks them, stamps
        ``meta.superseded_by`` + a ``supersedes`` edge on the loser,
        soft-deletes it, and logs ``duplicate_merged`` /
        ``soft_deleted_duplicate`` ref_events carrying ``reason``.

        ``id=`` is the *loser* (the ref that retires); ``merge_into`` is
        the *winner*. The call is caller-asserted but still gated on the
        shared title-compatibility check
        (:func:`precis.utils.title_merge.title_merge_refusal` plus a
        trigram-similarity floor — the same cutoffs
        ``reconcile_by_title_similarity`` and the mint-time stub guard
        use): a pair whose titles don't corroborate it refuses rather
        than retire a live ref on a maybe (gr501446 was a same-DOI pair
        that wasn't one work).

        Refuses (each with a ``next=``): a loser that isn't live
        (already merged → re-point with ``redirect_to``; retired
        otherwise → restore with ``retire: False`` first), a target that
        isn't live (missing, itself merged → aim at the chain end it
        names), a target equal to the loser, a missing ``reason``, and a
        title-gate failure naming the refusal (``short-title`` /
        ``year-unknown`` / ``year-mismatch`` / ``author-mismatch`` /
        low similarity) — fix the disagreeing field and retry. A
        ``short-title`` refusal on titles identical after normalisation
        also names the identical-title waiver leg that failed
        (:meth:`_identical_title_waiver_gap`, gr634191).

        Body chunk handles (gr690836) get a
        ``chunk_supersede`` redirect where a corresponding passage exists — onto its re-minted copy when the
        body moves, onto the survivor's same-``ord``/same-text chunk when
        it stays under the tombstone. The dry-run names how many handles
        move and how many dependants pin them (chunk-anchored links,
        ``meta.source_handle`` pins, stored groundings, ``pc<id>`` tokens
        in other chunks);
        when any pin exists the write refuses without
        ``args['confirm_chunk_pins']: True``.
        """
        from precis.ingest.dedup import merge_duplicate

        kind = self.spec.kind
        loser = self._resolve_door_subject(id, door="merge_into")
        if loser is None:
            raise NotFound(
                f"{kind} id={id!r} resolves to no ref (live or retired)",
                next=f"{render_verb('search', kind, q='...')} to find the ref",
            )
        loser_h = _pa(loser)
        if loser.retired_at is not None:
            if (loser.meta or {}).get("superseded_by") is not None:
                end_id = self.store.follow_supersede(loser.id)
                end_h = (
                    handle_registry.format_handle(kind, end_id)
                    if end_id is not None
                    else "its survivor"
                )
                raise BadInput(
                    f"{loser_h} is already merged into {end_h} — nothing to fold",
                    next=f"to aim its redirect at a different survivor: "
                    f"{render_verb('edit', kind, id=str(loser_h), args={'redirect_to': 'pa<M>', 'reason': '<why>'})}",
                )
            raise BadInput(
                f"{loser_h} is already retired — merge_into folds a live ref only",
                next=f"restore it first: {render_verb('edit', kind, id=str(loser_h), args={'retire': False, 'reason': '<why>'})}",
            )
        if not reason:
            raise BadInput(
                "args['merge_into'] needs args['reason'] — the dedup "
                "ref_events carry it",
                next=f"{render_verb('edit', kind, id=str(loser_h), args={'merge_into': 'pa<M>', 'reason': '<why>'})}",
            )
        tgt_raw = "" if target is None else str(target).strip()
        winner = self._resolve_ref_incl_retired(tgt_raw) if tgt_raw else None
        if winner is None:
            raise BadInput(
                f"merge_into={tgt_raw!r} resolves to no {kind} ref",
                next=f"{render_verb('search', kind, q='...')} for the live "
                "survivor's pa<id> or slug",
            )
        winner_h = _pa(winner)
        if winner.id == loser.id:
            raise BadInput(
                "merge_into names the record itself",
                next="pass the other live ref of the duplicate pair",
            )
        if winner.retired_at is not None:
            chain_end = self.store.follow_supersede(winner.id)
            if chain_end is not None:
                end_h = handle_registry.format_handle(winner.kind, chain_end)
                raise BadInput(
                    f"{winner_h} is itself merged into {end_h} — a merge "
                    "must land on a live ref",
                    next=f"{render_verb('edit', kind, id=str(loser_h), args={'merge_into': str(end_h), 'reason': str(reason)})}",
                )
            raise BadInput(
                f"{winner_h} is deleted (retired, no survivor) — a merge "
                "must land on a live ref",
                next=f"{render_verb('search', kind, q='...')} for a live target",
            )
        with self.store.pool.connection() as conn:
            row = conn.execute(
                "SELECT similarity(%s, %s)",
                (loser.title or "", winner.title or ""),
            ).fetchone()
        sim = float(row[0]) if row is not None and row[0] is not None else 0.0
        refusal = title_merge_refusal(
            loser.title,
            loser.year,
            loser.authors,
            winner.title,
            winner.year,
            winner.authors,
            sim=sim,
            unknown_year_min_sim=_MERGE_UNKNOWN_YEAR_SIM,
        )
        gap = (
            self._identical_title_waiver_gap(loser, winner, loser_h, winner_h)
            if refusal == "short-title"
            else None
        )
        if sim < _MERGE_TITLE_SIM_FLOOR or refusal is not None:
            raise BadInput(
                f"{loser_h} and {winner_h} fail the merge title gate "
                f"({refusal or 'low-similarity'}; sim {sim:.2f})"
                + (f" — {gap[0]}" if gap else ""),
                next=(
                    gap[1]
                    if gap
                    else f"if they are the same paper, fix the disagreeing "
                    f"field first ({render_verb('edit', kind, id=loser_h, title='<title>', year='<year>', authors=['<author>'])}) "
                    "then retry the merge_into call"
                ),
            )
        # Chunk-handle surface (gr690836): a body move re-mints every
        # pc<id> on the loser (each copy writes a chunk_supersede
        # redirect); a body the loser keeps stays under the tombstone and
        # only same-text handles redirect. The dependants below are what
        # silently died before the map existed — the merge spec asks the
        # dry-run and ack to name them, and a merge with pinned
        # dependants wants an explicit confirm.
        from precis.ingest.body_ops import probe_body
        from precis.ingest.dedup import pending_body_move

        with self.store.tx() as conn:
            if not dry:
                locked = conn.execute(
                    "SELECT retired_at FROM refs WHERE ref_id = ANY(%s) "
                    "ORDER BY ref_id FOR NO KEY UPDATE",
                    ([loser.id, winner.id],),
                ).fetchall()
                if len(locked) != 2 or any(row[0] is not None for row in locked):
                    raise BadInput(
                        "the merge pair changed while the merge was being prepared",
                        next="resolve both live refs again and retry merge_into",
                    )
            moves = pending_body_move(
                conn, survivor_ref_id=winner.id, duplicate_ref_id=loser.id
            )
            probe = probe_body(conn, loser.id)
            # Walk backward from the loser so earlier aliases inherit
            # the destination status of the passage they currently pin.
            # The next hop must fit within resolve_handle's eight-hop cap.
            rows = conn.execute(
                "WITH RECURSIVE pins(id, redirects, depth) AS ("
                " SELECT o.chunk_id, %s OR EXISTS ("
                "   SELECT 1 FROM chunks n WHERE n.ref_id = %s"
                "   AND n.ord = o.ord AND n.retired_at IS NULL"
                "   AND md5(n.text) = md5(o.text)), 0"
                " FROM chunks o WHERE o.ref_id = %s"
                " AND o.ord >= 0 AND o.retired_at IS NULL"
                " UNION ALL"
                " SELECT s.old_chunk_id, p.redirects, p.depth + 1"
                " FROM chunk_supersede s JOIN pins p ON s.new_chunk_id = p.id"
                " WHERE p.depth < 8 AND NOT EXISTS ("
                "   SELECT 1 FROM chunks c JOIN refs r USING (ref_id)"
                "   WHERE c.chunk_id = s.old_chunk_id AND r.retired_at IS NULL)"
                ") SELECT id, redirects AND depth < 8, depth FROM pins",
                ("body" in moves, winner.id, loser.id),
            ).fetchall()
            redirects = sum(1 for _, mapped, depth in rows if mapped and depth == 0)
            pin_rows = [
                (str(cid), handle, mapped)
                for cid, mapped, _ in rows
                if (handle := handle_registry.try_format(kind, cid, chunk=True))
                is not None
            ]
            pin_counts: dict[tuple[str, bool], int] = {}
            if pin_rows:
                ids, handles, mapped_flags = zip(*pin_rows, strict=True)
                pin_counts = {
                    (source, mapped): count
                    for source, mapped, count in conn.execute(
                        "WITH pins AS ("
                        " SELECT * FROM unnest(%s::text[], %s::text[], %s::bool[])"
                        " AS p(id, handle, redirects)"
                        "), affected AS ("
                        " SELECT 'anchor' AS source, p.redirects FROM links l"
                        " JOIN pins p ON p.id::bigint = l.src_chunk_id"
                        " UNION ALL"
                        " SELECT 'anchor', p.redirects FROM links l"
                        " JOIN pins p ON p.id::bigint = l.dst_chunk_id"
                        " UNION ALL"
                        " SELECT 'stored', p.redirects FROM links l"
                        " JOIN pins p ON l.meta->>'source_handle' = p.handle"
                        " UNION ALL"
                        " SELECT 'grounding', coalesce(h.redirects, i.redirects)"
                        " FROM groundings g CROSS JOIN LATERAL"
                        " jsonb_array_elements(g.pins) AS gp(pin)"
                        " LEFT JOIN pins h ON h.handle = gp.pin->>'handle'"
                        " LEFT JOIN pins i ON gp.pin->>'kind' = 'chunk'"
                        "                 AND i.id = gp.pin->>'id'"
                        " WHERE g.retired_at IS NULL"
                        " AND (h.id IS NOT NULL OR i.id IS NOT NULL)"
                        " UNION ALL"
                        " SELECT 'text', p.redirects FROM pins p JOIN chunks c"
                        " ON c.tsv @@ to_tsquery('english', p.handle)"
                        " JOIN refs r ON r.ref_id = c.ref_id"
                        " WHERE c.ref_id <> %s AND c.retired_at IS NULL"
                        " AND r.retired_at IS NULL"
                        ") SELECT source, redirects, count(*) FROM affected"
                        " GROUP BY source, redirects",
                        (list(ids), list(handles), list(mapped_flags), loser.id),
                    ).fetchall()
                }
            pinned_redirects = sum(n for (_, mapped), n in pin_counts.items() if mapped)
            pinned_dangling = sum(
                n for (_, mapped), n in pin_counts.items() if not mapped
            )
            pinned = pinned_redirects + pinned_dangling
            pin_detail = ", ".join(
                f"{pin_counts.get((source, True), 0) + pin_counts.get((source, False), 0)}"
                f" {label}"
                for source, label in (
                    ("anchor", "chunk-anchored link pin(s)"),
                    ("stored", "stored-handle pin(s)"),
                    ("grounding", "grounding pin(s)"),
                    ("text", "text pin(s)"),
                )
            )
            pin_outcome = (
                f"{pinned_redirects} pin(s) target redirecting handles, "
                f"{pinned_dangling} pin(s) target dangling handles"
            )
            if "body" in moves:
                chunk_note = (
                    f"{probe.chunks} chunk handle(s) re-mint under {winner_h} "
                    "(each pc<old> redirects to its copy via chunk_supersede)"
                )
            elif probe.chunks:
                chunk_note = (
                    f"{loser_h} keeps its {probe.chunks} chunk(s) under the "
                    f"tombstone — {redirects} pc<id>(s) redirect onto "
                    f"{winner_h}'s identical passages (ord + text hash), "
                    "the rest dangle"
                )
            else:
                chunk_note = "the loser has no body chunks"
            if dry:
                pin_note = (
                    f" {pinned} dependant(s) pin {loser_h}'s chunks "
                    f"({pin_detail}; {pin_outcome}) — the write needs "
                    "args['confirm_chunk_pins']: True."
                    if pinned
                    else ""
                )
                return Response(
                    body=(
                        f"DRY RUN (no write) - would fold {loser_h} into "
                        f"{winner_h}: identifiers, links and bib holds migrate "
                        f"to {winner_h}, its missing body/PDF move over, "
                        f"{loser_h} is soft-deleted with a supersede redirect "
                        "and ref_events 'duplicate_merged' / "
                        f"'soft_deleted_duplicate' are logged. {chunk_note}."
                        f"{pin_note}"
                    )
                )
            if pinned and not confirm_chunk_pins:
                raise BadInput(
                    f"{loser_h}'s chunks carry {pinned} pinned dependant(s) "
                    f"({pin_detail}; {pin_outcome}). Confirm the merge to proceed",
                    next=f"{render_verb('edit', kind, id=str(loser_h), args={'merge_into': str(winner_h), 'reason': str(reason), 'confirm_chunk_pins': True})}",
                )
            merge_duplicate(
                self.store,
                survivor_ref_id=winner.id,
                duplicate_ref_id=loser.id,
                source="agent",
                reason=reason,
                conn=conn,
            )
        moved_note = f"; {'/'.join(moves)} moved to {winner_h}" if moves else ""
        redirect_note = (
            f"; {redirects} pc<old> handle(s) now redirect via chunk_supersede"
            if redirects
            else ""
        )
        dependant_note = f"; {pin_outcome}" if pinned else ""
        return Response(
            body=(
                f"merged {loser_h} into {winner_h}: external identifiers, "
                f"links and bib holds migrated{moved_note}{redirect_note}"
                f"{dependant_note}; {loser_h} "
                "retired (supersede redirect; ref_events "
                "'duplicate_merged' / 'soft_deleted_duplicate' logged). "
                f"{loser_h} now resolves to {winner_h}."
            )
        )

    def _identical_title_waiver_gap(
        self, loser: Ref, winner: Ref, loser_h: str, winner_h: str
    ) -> tuple[str, str] | None:
        """Name the missing identical-title waiver leg (gr634191).

        :func:`title_merge_refusal` collapses every identical-title
        waiver miss into ``short-title``, so a confirmed pair with a
        two-word title (the td658522 wedge — sim 1.00, same DOI) refused
        with no hint which leg to fix. When the normalised titles ARE
        identical, name the failing leg and the ``edit`` that supplies
        it. ``(detail, next_hint)`` or ``None`` when the refusal isn't
        the identical-title case — the caller keeps the generic hint.
        Below the waiver's token floor no field edit lifts the gate:
        the hint then describes the limitation and the human merge
        door, never ``retire`` (a retire folds nothing and writes no
        supersede redirect, and the stub-retire guards refuse a ref
        that still carries identifiers, body or inbound cites).
        """
        key = _title_identity_key(loser.title)
        if key == "" or key != _title_identity_key(winner.title):
            return None
        kind = self.spec.kind
        if len(content_tokens(key)) < _MIN_IDENTICAL_TITLE_TOKENS:
            return (
                "identical title but under the identical-title waiver's "
                f"{_MIN_IDENTICAL_TITLE_TOKENS}-content-token floor — too "
                "generic to collapse on title alone; no field edit lifts "
                "the floor",
                "the title gate cannot confirm this pair — a human merges "
                "it (the paper page's duplicate-resolver merge door)",
            )
        gaps: list[str] = []
        fixes: list[str] = []
        yearless = [
            h for h, r in ((loser_h, loser), (winner_h, winner)) if r.year is None
        ]
        if yearless:
            gaps.append(f"year unknown on {' and '.join(yearless)}")
            fixes.extend(
                f"{render_verb('edit', kind, id=str(h), year='<pub year>')}"
                for h in yearless
            )
        a, b = _first_family(loser.authors), _first_family(winner.authors)
        authorless = [h for h, fam in ((loser_h, a), (winner_h, b)) if fam == ""]
        if authorless:
            gaps.append(f"no first author on {' and '.join(authorless)}")
            fixes.extend(
                f"{render_verb('edit', kind, id=str(h), authors=['Family, Given'])}"
                for h in authorless
            )
        elif a != b:
            gaps.append(f"first authors disagree ({a!r} vs {b!r})")
            fixes.append(
                f"correct the byline on the wrong side: {render_verb('edit', kind, id='<handle>', authors=['Family, Given'])}"
            )
        if not gaps:
            return None
        return (
            "identical title but " + "; ".join(gaps),
            "add the missing field(s) then retry the merge_into call: "
            + "; ".join(fixes),
        )

    def _retire_stub(
        self, id: str | int, retire: Any, *, reason: str, dry: bool, force: bool = False
    ) -> Response:
        """``edit(args={'retire': True, 'reason': ...})`` — retire a
        phantom stub; ``{'retire': False}`` un-retires it (gr509441).

        The door exists for refs that should never have been minted — a
        body-less stub whose title describes rather than names a paper,
        with no external identifier and no inbound cites. Anything more
        is not a phantom: the guards below refuse (each with a
        ``next=``) a ref that still carries live body chunks, an attached
        PDF, a non-``cite_key`` identifier, a live inbound cite edge
        (``cites`` / ``cited-by`` / ``awaits-evidence``), a ``[pa<id>]`` /
        ``§<cite_key>`` token in a live chunk, a ``paper_bib_entries``
        held cite, or a merge tombstone redirecting through it — the
        merge-survivor case, where each tombstone's redirect must be
        moved to another survivor via ``redirect_to`` FIRST.

        ``retire`` writes a ``deleted`` ref_event (the same tombstone
        convention ``delete`` uses, so a later ``get``'s ``Gone`` reads
        the reason); ``retire: False`` on the tombstone restores it and
        logs ``restored`` — the inverse call, so the door undoes itself.
        A merge tombstone (``meta.superseded_by``) is refused on both
        directions: re-point it with ``redirect_to``, don't resurrect it.

        ``force=True`` explicitly bypasses the phantom-only guards for
        an unwanted paper, including one carrying body/PDF/identifiers
        or inbound citations. It still requires a reason and preserves
        chunks, stored PDFs, identifiers and links; only ``retired_at``
        changes. The receipt reports the inbound link count and undo.
        """
        kind = self.spec.kind
        ref = self._resolve_door_subject(id, door="retire")
        if ref is None:
            raise NotFound(
                f"{kind} id={id!r} resolves to no ref (live or retired)",
                next=f"{render_verb('search', kind, q='...')} to find the ref",
            )
        handle = _pa(ref)
        force_call = f"{render_verb('edit', kind, id=str(handle), args={'retire': True, 'force': True, 'reason': '<why>'})}"
        if not _args_truthy(retire):
            return self._unretire_stub(ref, reason=reason, dry=dry)
        if not reason:
            raise BadInput(
                "args['retire'] needs a nonblank args['reason'] — the deleted "
                "ref_event carries it",
                next=force_call
                if force
                else f"{render_verb('edit', kind, id=str(handle), args={'retire': True, 'reason': '<why>'})}",
            )
        if ref.retired_at is not None:
            if (ref.meta or {}).get("superseded_by") is not None:
                raise BadInput(
                    f"{handle} is already a merge tombstone — its "
                    "superseded_by pointer is the redirect",
                    next=f"re-point it with "
                    f"{render_verb('edit', kind, id=handle, args={'redirect_to': '<pa<M>>', 'reason': '<why>'})}",
                )
            raise BadInput(
                f"{handle} is already retired",
                next=f"undo with {render_verb('edit', kind, id=str(handle), args={'retire': False, 'reason': '<why>'})}",
            )
        with self.store.pool.connection() as conn:
            blockers = [] if force else _retire_blockers(conn, ref)
            inbound_row = conn.execute(
                "SELECT count(*) FROM links WHERE dst_ref_id = %s", (ref.id,)
            ).fetchone()
            inbound = inbound_row[0] if inbound_row is not None else 0
        if blockers:
            raise BadInput(
                f"{handle} is not a phantom stub — refusing to retire: "
                + "; ".join(blockers),
                next=force_call,
            )
        if dry:
            return Response(
                body=(
                    f"DRY RUN (no write) - would retire {handle}: "
                    "retired_at set and a 'deleted' ref_event logged; "
                    "chunks, stored PDF, identifiers and links kept. "
                    f"Inbound links: {inbound}."
                )
            )
        with self.store.tx() as conn:
            # Re-check inside the transaction: the guards above read on a
            # pooled conn, so a concurrent import/link between the two
            # could slip a blocker past them (TOCTOU).
            blockers = [] if force else _retire_blockers(conn, ref)
            if blockers:
                raise BadInput(
                    f"{handle} is not a phantom stub — refusing to retire: "
                    + "; ".join(blockers),
                    next=force_call,
                )
            inbound_row = conn.execute(
                "SELECT count(*) FROM links WHERE dst_ref_id = %s", (ref.id,)
            ).fetchone()
            inbound = inbound_row[0] if inbound_row is not None else 0
            # The event goes in BEFORE the UPDATE: migration 0229's
            # trail trigger writes its own ('db','retired') row unless a
            # ref_event for this ref already exists in this tx, so
            # appending first keeps exactly one row — ours, with reason.
            self.store.append_event(
                ref.id,
                source="agent",
                event="deleted",
                payload={"reason": reason, "force": force, "inbound_links": inbound},
                conn=conn,
            )
            self.store.retire_ref(ref.id, conn=conn)
        return Response(
            body=(
                f"retired {handle} (soft-deleted; ref_event 'deleted' "
                "logged). Chunks, stored PDF, identifiers and links kept. "
                f"Inbound links: {inbound}. Undo: {render_verb('edit', kind, id=str(handle), args={'retire': False, 'reason': '<why>'})}"
            )
        )

    def _unretire_stub(self, ref: Ref, *, reason: str, dry: bool) -> Response:
        """``args={'retire': False}`` — undo of :meth:`_retire_stub`.

        Restores a plain tombstone via :meth:`Store.restore_ref` (clears
        ``retired_at``; body rows were never removed) and logs a
        ``restored`` ref_event. Refuses a live ref (nothing to undo), a
        merge tombstone — restoring one would fork the supersede
        redirect, which is ``redirect_to``'s job — and a missing
        ``reason``.
        """
        kind = self.spec.kind
        handle = _pa(ref)
        if not reason:
            raise BadInput(
                "args['retire']=False needs args['reason'] — the "
                "restored ref_event carries it",
                next=f"{render_verb('edit', kind, id=str(handle), args={'retire': False, 'reason': '<why>'})}",
            )
        if ref.retired_at is None:
            raise BadInput(
                f"{handle} is live — retire=False only restores a retired ref",
                next=f"retire it first: {render_verb('edit', kind, id=str(handle), args={'retire': True, 'reason': '<why>'})}",
            )
        if (ref.meta or {}).get("superseded_by") is not None:
            raise BadInput(
                f"{handle} is a merge tombstone — restoring it would "
                "fork the supersede redirect",
                next=f"re-point the redirect instead: "
                f"{render_verb('edit', kind, id=handle, args={'redirect_to': '<pa<M>>', 'reason': '<why>'})}",
            )
        if dry:
            return Response(
                body=(
                    f"DRY RUN (no write) - would restore {handle}: "
                    "retired_at cleared and a 'restored' ref_event logged."
                )
            )
        with self.store.tx() as conn:
            # Same ordering as retire: the event precedes the UPDATE so
            # the 0229 trail trigger suppresses its own 'restored' row.
            self.store.append_event(
                ref.id,
                source="agent",
                event="restored",
                payload={"reason": reason},
                conn=conn,
            )
            self.store.restore_ref(ref.id, conn=conn)
        return Response(
            body=(
                f"restored {handle} (retired_at cleared; ref_event 'restored' logged)."
            )
        )

    # -- body ops (gr514995): detach / re-home / re-parent / clear abstract --

    def _require_live_body_ref(self, id: str | int, door: str) -> tuple[Ref, str]:
        """Resolve a body-op's source ref; refuse a tombstone/retired ref.

        The doors act on a *live* ref — a merged tombstone's body is the
        survivor's to manage (``move_body_to`` is the one exception: it
        resolves itself so the gr548654 carry can run — a merged
        tombstone's leftover body MAY move to its own bodiless survivor),
        and a plain-retired one restores first.
        Resolution goes through :meth:`_resolve_door_subject`: these are
        destructive/identity-changing doors, so a slug that reaches the
        live ref only through a merge-re-homed alias refuses the same
        way ``retire`` does. Returns ``(ref, handle)``."""
        kind = self.spec.kind
        ref = self._resolve_door_subject(id, door=door)
        if ref is None:
            raise NotFound(
                f"{kind} id={id!r} resolves to no ref (live or retired)",
                next=f"{render_verb('search', kind, q='...')} to find the ref",
            )
        handle = _pa(ref)
        if ref.retired_at is not None:
            if (ref.meta or {}).get("superseded_by") is not None:
                raise self._merge_tombstone_body_refusal(ref, handle)
            raise BadInput(
                f"{handle} is retired — {door} acts on a live ref",
                next=f"restore it first: {render_verb('edit', kind, id=str(handle), args={'retire': False, 'reason': '<why>'})}",
            )
        return ref, handle

    def _merge_tombstone_body_refusal(self, ref: Ref, handle: str) -> BadInput:
        """The merge-tombstone refusal for the body doors (gr548654).

        ``next=`` names the one door a tombstone's leftover body CAN take
        — ``move_body_to`` onto its own merge survivor, addressed by
        numeric ref_id — when the survivor still holds no body chunks and
        no pdf (the same predicate the merge-time carry applies,
        :func:`precis.ingest.dedup.pending_body_move` + a stub probe);
        otherwise the survivor manages it and the ``next=`` just names
        the redirect."""
        kind = self.spec.kind
        hint = f"{render_verb('get', kind, id=str(handle))} to see which survivor it redirects to"
        surv = (ref.meta or {}).get("superseded_by")
        try:
            surv_id = int(surv) if surv is not None else None
        except (TypeError, ValueError):
            surv_id = None
        if surv_id is not None:
            from precis.ingest.body_ops import probe_body
            from precis.ingest.dedup import pending_body_move

            with self.store.pool.connection() as conn:
                moves = pending_body_move(
                    conn, survivor_ref_id=surv_id, duplicate_ref_id=ref.id
                )
                survivor_stub = probe_body(conn, surv_id).is_stub
            if moves and survivor_stub:
                surv_h = handle_registry.format_handle(kind, surv_id)
                hint = (
                    "its leftover body moves to its own survivor only: "
                    f"{render_verb('edit', kind, id=ref.id, args={'move_body_to': str(surv_h), 'reason': '<why>'})}"
                )
        return BadInput(
            f"{handle} is a merge tombstone — its leftover body is the "
            "survivor's to manage",
            next=hint,
        )

    @staticmethod
    def _require_reason(
        reason: str, door: str, kind: str, handle: str, arg: Any = True
    ) -> None:
        """Every body door carries the caller's reason into its ref_event."""
        if not reason:
            raise BadInput(
                f"args['{door}'] needs args['reason'] — the ref_event carries it",
                next=render_verb(
                    "edit", kind, id=handle, args={door: arg, "reason": "<why>"}
                ),
            )

    def _drop_body(
        self,
        id: str | int,
        *,
        reason: str,
        dry: bool,
        keep_pdf: bool = False,
        pdf_sha256: Any = None,
    ) -> Response:
        """``edit(args={'drop_body': True})`` — detach the body, keep the
        record (gr514995).

        The wrong-PDF repair's class-b door: DELETEs the ref's ``ord >= 0``
        chunks (the cascade clears embeddings/summaries/citations/blobs),
        NULLs ``refs.pdf_sha256``/``pdf_pages``, removes the content-derived
        identifiers (``pdf_sha256``/``content_hash``/``paper_id``/``pub_id``)
        and strips the extraction meta keys — title, year, authors,
        bibliographic identifiers, cite_key and card chunks stay, so the
        ref is a stub the fetcher can re-chase. No retire, no redirect.

        ``args['keep_pdf']: True`` keeps the attachment instead
        (gr513878): the pointer and its ``pdf_sha256`` identifier row
        survive, leaving a bodiless ref the ``paper_reconcile`` pass /
        ``precis bodiless-heal`` re-extracts from the *stored* file — the
        repair for a ref whose body came from the wrong PDF while the
        right one is already attached. ``args['pdf_sha256']: '<sha>'``
        names the file to keep when the ref is attached to several
        (required then; a named sha that is attached but not the pointer
        re-points ``refs.pdf_sha256`` at it).
        """
        from precis.ingest import body_ops, paper_dump

        kind = self.spec.kind
        ref, handle = self._require_live_body_ref(id, "drop_body")
        self._require_reason(reason, "drop_body", kind, handle)
        named = None if pdf_sha256 is None else str(pdf_sha256).strip() or None
        kept_sha: str | None = None
        switched = False
        with self.store.pool.connection() as conn:
            probe = body_ops.probe_body(conn, ref.id)
            if keep_pdf:
                kept_sha, switched = body_ops.resolve_kept_pdf(
                    conn, ref.id, named=named
                )
            undo = paper_dump.undo_line(conn, ref.id, handle)
        _refuse_oversized_body(probe, "drop_body", handle)
        # A stub carrying stale content ids / body meta is still a drop
        # target — detach_body cleans exactly those (gr515106 LOW).
        if probe.is_stub and not probe.identifiers and not probe.meta_keys:
            return Response(
                body=f"no change: {handle} already holds no body and no PDF."
            )
        if dry:
            dropped_ids = _dropped_content_ids(probe.identifiers, kept_sha)
            pdf_note = "pdf_sha256 cleared, " if probe.pdf else ""
            if kept_sha is not None:
                pdf_note = (
                    f"pdf re-pointed to {kept_sha} (pdf_pages cleared — the "
                    "span was the dropped file's), "
                    if switched
                    else f"pdf {kept_sha} kept (pointer, pages and its "
                    "pdf_sha256 identifier row retained), "
                )
            return Response(
                body=(
                    f"DRY RUN (no write) - would drop {handle}'s body: "
                    f"{probe.chunks} chunk(s) + {probe.embeddings} embedding "
                    f"row(s) deleted"
                    f"{_retired_note(probe)}, "
                    f"{probe.chunk_links_total} chunk link(s) removed, "
                    f"{pdf_note}content ids "
                    f"removed ({', '.join(dropped_ids) or 'none'}), "
                    f"meta keys stripped ({', '.join(probe.meta_keys) or 'none'}); "
                    "a 'body_dropped' ref_event logged."
                    + (
                        " The kept pdf leaves the ref a bodiless-heal "
                        "candidate — the paper_reconcile pass / "
                        "'precis bodiless-heal' re-extracts the stored file."
                        if kept_sha is not None
                        else ""
                    )
                    + f"\n\n{undo}"
                )
            )
        with _body_op_tx(self.store, "drop_body") as conn:
            # Same TOCTOU pin as _move_body_to/_split_body: the probe ran
            # outside the tx — lock the ref row (dedup's FOR NO KEY UPDATE
            # pattern) and re-verify it is still live, else a concurrent
            # merge_into could tombstone it between check and delete.
            row = conn.execute(
                "SELECT retired_at, meta->>'superseded_by' "
                "FROM refs WHERE ref_id = %s FOR NO KEY UPDATE",
                (ref.id,),
            ).fetchone()
            if row is None or row[0] is not None or row[1] is not None:
                raise BadInput(
                    f"{handle} was retired or merged since the check — "
                    "a body drop needs a live ref",
                    next=f"re-resolve and retry: {render_verb('edit', kind, id=str(handle), args={'drop_body': True, 'reason': str(reason)})}",
                )
            report = body_ops.detach_body(
                ref_id=ref.id,
                conn=conn,
                keep_pdf=keep_pdf,
                pdf_sha256=named,
            )
            self.store.append_event(
                ref.id,
                source="agent",
                event="body_dropped",
                payload={
                    "reason": reason,
                    "body_chunks": report.chunks,
                    "retired_chunks": report.retired_chunks,
                    "embeddings": report.embeddings,
                    "chunk_links_removed": report.chunk_links_removed,
                    "pdf_cleared": report.pdf and report.kept_pdf is None,
                    "pdf_kept": report.kept_pdf,
                    "pdf_repointed": report.pdf_repointed,
                    "identifiers_removed": _dropped_content_ids(
                        report.identifiers, report.kept_pdf
                    ),
                },
                conn=conn,
            )
        if report.kept_pdf is not None:
            pdf_note = (
                f"pdf re-pointed to {report.kept_pdf} (pdf_pages cleared — "
                "the span was the dropped file's)"
                if report.pdf_repointed
                else f"pdf {report.kept_pdf} kept"
            )
            return Response(
                body=(
                    f"dropped {handle}'s body: {report.chunks} chunk(s) + "
                    f"{report.embeddings} embedding row(s) deleted"
                    f"{_retired_note(report)}, "
                    f"{report.chunk_links_removed} chunk link(s) removed; "
                    f"{pdf_note} — the ref is a bodiless "
                    "stub whose stored file the paper_reconcile pass / "
                    "'precis bodiless-heal' re-extracts "
                    "(ref_event 'body_dropped' logged)."
                )
            )
        return Response(
            body=(
                f"dropped {handle}'s body: {report.chunks} chunk(s) + "
                f"{report.embeddings} embedding row(s) deleted"
                f"{_retired_note(report)}, "
                f"{report.chunk_links_removed} chunk link(s) removed"
                f"{', pdf_sha256 cleared' if report.pdf else ''}; "
                "bibliographic metadata kept — the ref is a stub again "
                "(ref_event 'body_dropped' logged). Refetch with "
                f"{render_verb('put', kind, id=str(handle), pdf_url='<pdf_url>')}."
            )
        )

    def _reextract(
        self,
        id: str | int,
        *,
        reason: str,
        dry: bool,
        pdf_sha256: Any = None,
    ) -> Response:
        """``edit(args={'reextract': True})`` — re-extract the body from
        the stored pdf on a worker (gr517423 slice 4).

        The repair for a ref whose *extraction* went wrong while the
        attached file is right. The call only validates and enqueues —
        per the Opus ruling it never drops the body: the ``paper_reextract``
        job (``job_inproc`` — Marker minutes per file is far too slow for
        the call) resolves the file, runs a ``pdf_identity`` gate against
        the ref's title/DOI, extracts, then swaps old body for new in one
        locked transaction, re-pointing ``refs.pdf_sha256`` when the named
        sha differs. A failed extraction leaves the ref exactly as it was.
        ``args['pdf_sha256']: '<sha>'`` names the file to re-extract when
        the ref is attached to several — the same naming rule ``keep_pdf``
        uses. The job's outcome lands on ``meta.reextract`` (a
        non-extracted verdict also logs ``reextract_failed``); a file
        held only on another node parks the job for a retry, and a file
        no node holds refuses here.
        """
        from precis.ingest import body_ops, paper_dump
        from precis.workers.job_types import paper_reextract

        kind = self.spec.kind
        ref, handle = self._require_live_body_ref(id, "reextract")
        self._require_reason(reason, "reextract", kind, handle)
        named = None if pdf_sha256 is None else str(pdf_sha256).strip() or None
        with self.store.pool.connection() as conn:
            probe = body_ops.probe_body(conn, ref.id)
            # A re-extract has nothing to read without an attached file —
            # refuse before resolve_kept_pdf, whose next= points at the
            # plain drop rather than the file the caller actually needs.
            if not probe.pdf and not any(
                i.startswith("pdf_sha256:") for i in probe.identifiers
            ):
                raise BadInput(
                    f"{handle} holds no pdf — there is no stored file to "
                    "re-extract from",
                    next=f"attach one first: {render_verb('put', kind, id=str(handle), pdf_url='https://…/x.pdf')}"
                    ", then re-run "
                    "the reextract",
                )
            kept_sha, switched = body_ops.resolve_kept_pdf(conn, ref.id, named=named)
            ptr_row = conn.execute(
                "SELECT pdf_sha256 FROM refs WHERE ref_id = %s", (ref.id,)
            ).fetchone()
            pointer = str(ptr_row[0]).strip() if ptr_row and ptr_row[0] else None
            undo = paper_dump.undo_line(conn, ref.id, handle)
        # Cheap presence refusal: refuse only a sha the ledger has
        # *swept and found absent everywhere* — a never-swept sha (the
        # reconcile pass hasn't judged it yet) is unknown, not missing,
        # and goes through to the job, which defers or fails correctly
        # (gr517423 r3 finding D).
        if self.store.pdf_missing(kept_sha):
            raise BadInput(
                f"{handle}'s pdf {kept_sha[:16]}… is held on no node — "
                "there is no file to re-extract from",
                next=f"attach a copy first: {render_verb('put', kind, id=str(handle), pdf_url='https://…/x.pdf')}"
                f", "
                "or restore the file into the corpus, then re-run",
            )
        switch_note = (
            f" and re-point pdf_sha256 from {pointer} to {kept_sha}" if switched else ""
        )
        refinement = bool((ref.meta or {}).get("needs_refinement"))
        key = paper_reextract.idem_key(ref.id, kept_sha)
        if refinement:
            key += ":refinement-v1"
        if dry:
            return Response(
                body=(
                    f"DRY RUN (no write) - would queue paper_reextract "
                    f"(job_inproc, idem_key "
                    f"'{key}') to "
                    f"re-extract {handle} from stored pdf {kept_sha}"
                    f"{switch_note}. The job probes the file, checks its "
                    "leading pages against this paper's title/DOI, "
                    "extracts, then swaps the current body "
                    f"({probe.chunks} chunk(s), {probe.embeddings} "
                    "embedding row(s), "
                    f"{probe.chunk_links_total} chunk link(s) removed) "
                    "for the new one in one "
                    "transaction — the old body survives any failure. "
                    f"\n\n{undo}"
                )
            )
        hub = self.hub if self.hub is not None else Hub(store=self.store)
        resp = hub.sibling("job").put(
            job_type=paper_reextract.JOB_TYPE,
            executor="job_inproc",
            parent_id=ref.id,
            params={
                "ref_id": ref.id,
                "pdf_sha256": kept_sha,
                "reason": reason,
            },
            idem_key=key,
        )
        state = "already queued" if getattr(resp, "reused", False) else "queued"
        return Response(
            body=(
                f"{state}: re-extract {handle} from stored pdf {kept_sha}"
                f"{switch_note} — the body swap happens inside job id="
                f"{resp.ref_id} (the current body stays until the new "
                "one lands). "
                f"{_paper_job_follow_up(resp.ref_id)} "
                "The outcome lands on the paper's meta.reextract."
            )
        )

    def _move_body_to(
        self, id: str | int, target: Any, *, reason: str, dry: bool
    ) -> Response:
        """``edit(args={'move_body_to': <live paper>})`` — hand this ref's
        body to a bodiless live ref (gr514995).

        The b+move repair door: the body's *content* (chunks, embeddings,
        summaries, citations, blobs, pdf, content ids, extraction meta
        keys) lands on the target; the donor keeps its metadata,
        identifiers and cite_key and ends a live stub — no retire, no
        identifier migration, no supersede redirect (that is
        ``merge_into``'s job for a same-paper pair). The target must hold
        zero ``ord >= 0`` chunks and no pdf of its own — two files can't
        both be the body, and pairing a pdf-less donor's body text with a
        file it wasn't extracted from is unverifiable (the target
        re-extracts from its own pdf via ``precis bodiless-heal``).

        One tombstone case runs too (gr548654): a merge that predates the
        merge-time carry stranded the only body on the loser. When the
        donor is a merge tombstone and the target is ITS OWN
        ``superseded_by`` survivor — still holding no body chunks and no
        pdf — the door carries the leftover body across the redirect and
        stamps the tombstone's ``meta.garden_merge`` the way the merge
        itself would have (``body_moved`` / ``body_moved_from``). Every
        other tombstone move keeps the plain refusal: a different target,
        or a survivor that already has a body/pdf, refuses on the
        ordinary target checks. Address the tombstone by numeric ref_id
        (a ``pa<loser>`` handle also reaches it — the dispatcher routes
        the tombstone ref_id for this door, gr501446's wiring).
        """
        from precis.ingest import body_ops, paper_dump

        kind = self.spec.kind
        donor = self._resolve_door_subject(id, door="move_body_to")
        if donor is None:
            raise NotFound(
                f"{kind} id={id!r} resolves to no ref (live or retired)",
                next=f"{render_verb('search', kind, q='...')} to find the ref",
            )
        donor_h = _pa(donor)
        tombstone_surv: int | None = None
        if donor.retired_at is not None:
            surv = (donor.meta or {}).get("superseded_by")
            try:
                tombstone_surv = int(surv) if surv is not None else None
            except (TypeError, ValueError):
                tombstone_surv = None
            if tombstone_surv is None:
                raise BadInput(
                    f"{donor_h} is retired — move_body_to acts on a live ref",
                    next=f"restore it first: {render_verb('edit', kind, id=str(donor_h), args={'retire': False, 'reason': '<why>'})}",
                )
        self._require_reason(reason, "move_body_to", kind, donor_h, arg="pa<M>")
        tgt_raw = "" if target is None else str(target).strip()
        tgt = self._resolve_ref_incl_retired(tgt_raw) if tgt_raw else None
        if tgt is None:
            raise BadInput(
                f"move_body_to={tgt_raw!r} resolves to no {kind} ref",
                next=f"{render_verb('search', kind, q='...')} for the live "
                "target's pa<id> or slug",
            )
        tgt_h = _pa(tgt)
        if tgt.id == donor.id:
            raise BadInput(
                "move_body_to names the record itself",
                next="pass the other live ref the body belongs to",
            )
        if tombstone_surv is not None and tgt.id != tombstone_surv:
            raise self._merge_tombstone_body_refusal(donor, donor_h)
        if tgt.retired_at is not None:
            chain_end = self.store.follow_supersede(tgt.id)
            if chain_end is not None:
                end_h = handle_registry.format_handle(tgt.kind, chain_end)
                raise BadInput(
                    f"{tgt_h} is itself merged into {end_h} — a move must "
                    "land on a live ref",
                    next=f"{render_verb('edit', kind, id=str(donor_h), args={'move_body_to': str(end_h), 'reason': str(reason)})}",
                )
            raise BadInput(
                f"{tgt_h} is deleted (retired, no survivor) — a move must "
                "land on a live ref",
                next=f"{render_verb('search', kind, q='...')} for a live target",
            )
        with self.store.pool.connection() as conn:
            src_probe = body_ops.probe_body(conn, donor.id)
            tgt_probe = body_ops.probe_body(conn, tgt.id)
            undo = paper_dump.undo_line(conn, donor.id, donor_h)
        _refuse_oversized_body(src_probe, "move_body_to", donor_h)
        if src_probe.is_stub:
            return Response(
                body=f"no change: {donor_h} holds no body and no PDF to move."
            )
        if tgt_probe.chunks:
            raise BadInput(
                f"{tgt_h} already holds {tgt_probe.chunks} body chunk(s) — "
                "a move lands only on an empty ref",
                next=f"if the pair is the same paper, merge instead: "
                f"{render_verb('edit', kind, id=str(donor_h), args={'merge_into': str(tgt_h), 'reason': '<why>'})}"
                f"; if {tgt_h}'s "
                f"body is the wrong one, drop it first: {render_verb('edit', kind, id=str(tgt_h), args={'drop_body': True, 'reason': '<why>'})}",
            )
        if src_probe.pdf and tgt_probe.pdf:
            raise BadInput(
                f"{tgt_h} already holds a pdf — two files can't both be the body",
                next="decide which file is right first "
                "(drop_body on the wrong side), then retry",
            )
        if tgt_probe.pdf:
            raise BadInput(
                f"{tgt_h} holds a pdf and {donor_h} holds none — the move "
                "would weld body text extracted from a different file "
                f"onto {tgt_h}'s pdf",
                next=f"re-extract {tgt_h}'s body from its own pdf "
                "instead ('precis bodiless-heal' judges and extracts a "
                "pdf-holding bodiless ref); if this body truly is "
                f"{tgt_h}'s, drop the pdf first: "
                f"{render_verb('edit', kind, id=tgt_h, args={'drop_body': True, 'reason': '<why>'})}",
            )
        donor_end = (
            "stays a retired tombstone (meta.garden_merge records the carry)"
            if tombstone_surv is not None
            else "keeps its metadata and ends a live stub"
        )
        if dry:
            return Response(
                body=(
                    f"DRY RUN (no write) - would move {donor_h}'s body to "
                    f"{tgt_h}: {src_probe.chunks} chunk(s) + "
                    f"{src_probe.embeddings} embedding row(s) re-inserted "
                    f"under {tgt_h} (summaries/citations/blobs follow), "
                    f"{src_probe.chunk_links} chunk link(s) re-pointed"
                    f"{_links_removed_note(src_probe)}, "
                    f"{'pdf moved, ' if src_probe.pdf else ''}content ids "
                    f"({', '.join(src_probe.identifiers) or 'none'}) and "
                    "extraction meta keys handed over; "
                    f"{donor_h} {donor_end}; "
                    "'body_moved' ref_events logged on both.\n\n"
                    f"{undo}"
                )
            )
        with _body_op_tx(self.store, "move_body_to") as conn:
            # Re-check inside the tx (TOCTOU): the probe ran outside it.
            # FOR NO KEY UPDATE pins both ref rows (dedup's pattern) so a
            # concurrent retire/merge/pdf-write can't slip past; then the
            # same conditions the pre-checks proved are re-verified.
            # ORDER BY ref_id takes the two locks in one fixed order, so
            # two opposing moves can't deadlock — one would still surface
            # as Upstream via _body_op_tx.
            locked = {
                int(r[0]): r
                for r in conn.execute(
                    "SELECT ref_id, pdf_sha256, retired_at, "
                    "       meta->>'superseded_by' "
                    "FROM refs WHERE ref_id = ANY(%s) "
                    "ORDER BY ref_id FOR NO KEY UPDATE",
                    ([donor.id, tgt.id],),
                )
            }
            for ref_id, handle in ((donor.id, donor_h), (tgt.id, tgt_h)):
                row = locked.get(ref_id)
                if tombstone_surv is not None and ref_id == donor.id:
                    # The donor is MEANT to be the tombstone — stale only
                    # if it came back live or now points elsewhere.
                    ok = (
                        row is not None
                        and row[2] is not None
                        and row[3] is not None
                        and row[3] == str(tgt.id)
                    )
                    msg = (
                        f"{handle} was restored or re-pointed since the "
                        "check — the carry needs it still its survivor's "
                        "tombstone"
                    )
                    retry_tgt = tgt_h
                else:
                    ok = row is not None and row[2] is None and row[3] is None
                    msg = (
                        f"{handle} was retired or merged since the check — "
                        "a body move needs both refs live"
                    )
                    retry_tgt = "<live target>"
                if not ok:
                    raise BadInput(
                        msg,
                        next=f"re-resolve and retry: {render_verb('edit', kind, id=str(donor_h), args={'move_body_to': str(retry_tgt), 'reason': str(reason)})}",
                    )
            if conn.execute(
                "SELECT 1 FROM chunks WHERE ref_id = %s AND ord >= 0 LIMIT 1",
                (tgt.id,),
            ).fetchone():
                raise BadInput(
                    f"{tgt_h} gained a body since the check — a move "
                    "lands only on an empty ref",
                    next=f"retry, or drop it first: "
                    f"{render_verb('edit', kind, id=tgt_h, args={'drop_body': True, 'reason': '<why>'})}",
                )
            if locked[tgt.id][1] is not None and locked[donor.id][1] is not None:
                raise BadInput(
                    f"{tgt_h} gained a pdf since the check — two files "
                    "can't both be the body",
                    next="decide which file is right first "
                    "(drop_body on the wrong side), then retry",
                )
            if locked[tgt.id][1] is not None:
                raise BadInput(
                    f"{tgt_h} gained a pdf since the check and {donor_h} "
                    "has none — the move would weld body text extracted "
                    "from a different file onto it",
                    next=f"re-extract {tgt_h} from its own pdf "
                    "('precis bodiless-heal'), or drop the pdf first: "
                    f"{render_verb('edit', kind, id=str(tgt_h), args={'drop_body': True, 'reason': '<why>'})}",
                )
            moves: list[str] = []
            if tombstone_surv is not None:
                from precis.ingest.dedup import pending_body_move

                moves = pending_body_move(
                    conn, survivor_ref_id=tgt.id, duplicate_ref_id=donor.id
                )
            report = body_ops.move_body(
                src_ref_id=donor.id,
                dst_ref_id=tgt.id,
                conn=conn,
                redirect_chunks=tombstone_surv is not None,
            )
            if moves:
                # The carry's audit, stamped the way apply_merge would
                # have stamped it at merge time (gr548654): jsonb_set
                # merges under garden_merge so the merge's own keys
                # (merge_id, winner, links) survive.
                from psycopg.types.json import Jsonb

                conn.execute(
                    "UPDATE refs SET meta = jsonb_set("
                    "coalesce(meta, '{}'::jsonb), '{garden_merge}', "
                    "coalesce(meta->'garden_merge', '{}'::jsonb) || "
                    "%s::jsonb, true), updated_at = now() "
                    "WHERE ref_id = %s",
                    (
                        Jsonb(
                            {
                                "body_moved": moves,
                                "body_moved_from": donor.id,
                            }
                        ),
                        donor.id,
                    ),
                )
            cards = body_ops.ensure_paper_cards(conn, tgt.id)
            payload = {
                "reason": reason,
                "body_chunks": report.chunks,
                "retired_chunks": report.retired_chunks,
                "embeddings": report.embeddings,
                "chunk_links_repointed": report.chunk_links,
                "chunk_links_removed": report.chunk_links_removed,
                "pdf_moved": report.pdf,
                "identifiers_moved": report.identifiers,
                "cards_written": cards,
            }
            self.store.append_event(
                donor.id,
                source="agent",
                event="body_moved",
                payload={**payload, "moved_to": tgt.id},
                conn=conn,
            )
            self.store.append_event(
                tgt.id,
                source="agent",
                event="body_moved",
                payload={**payload, "moved_from": donor.id},
                conn=conn,
            )
        return Response(
            body=(
                f"moved {donor_h}'s body to {tgt_h}: {report.chunks} "
                f"chunk(s) + {report.embeddings} embedding row(s) "
                f"re-inserted{_retired_note(report)}, "
                f"{report.chunk_links} chunk link(s) re-pointed"
                f"{_links_removed_note(report)}"
                f"{', pdf moved' if report.pdf else ''}; "
                f"{donor_h} {donor_end}; "
                "ref_events 'body_moved' logged on both."
            )
        )

    def _pdf_target_ready(self, tgt_probe: Any, tgt_h: str, kind: str) -> None:
        """Refuse a ``move_pdf_to``/``attach_pdf`` target that isn't a
        bodiless, pdf-less live ref (gr517423 slice 5): a body present
        points at ``drop_body``, a pdf already held at ``reextract``."""
        if tgt_probe.chunks:
            raise BadInput(
                f"{tgt_h} already holds {tgt_probe.chunks} body chunk(s) — "
                "a pdf move lands only on a bodiless ref",
                next=f"drop the body first: {render_verb('edit', kind, id=str(tgt_h), args={'drop_body': True, 'reason': '<why>'})}",
            )
        if tgt_probe.pdf:
            raise BadInput(
                f"{tgt_h} already holds a pdf — one ref, one file",
                next=f"re-extract it from that file instead: "
                f"{render_verb('edit', kind, id=str(tgt_h), args={'reextract': True, 'reason': '<why>'})}"
                ", or drop the "
                f"pdf first: {render_verb('edit', kind, id=str(tgt_h), args={'drop_body': True, 'reason': '<why>'})}",
            )

    def _rekey(
        self, id: str | int, new_key: Any, *, reason: str, dry: bool
    ) -> Response:
        """Use the same cite-key and PDF rename operation as the web editor.

        The corpus-mount probes and DB lock waits inside run under the
        same wall-clock bound the web route applies
        (:data:`~precis.store.paper_rekey.REKEY_DEADLINE_S`) — here via a
        bounded worker thread rather than ``asyncio.wait_for``; an
        expired bound abandons the thread, which may still complete the
        rename in the background.
        """
        from precis.store.paper_rekey import REKEY_DEADLINE_S, rekey_paper
        from precis.utils.deadline import DeadlineExceeded, call_with_deadline

        ref_id = self._resolve_paper_ref_id(id)
        try:
            body = call_with_deadline(
                lambda: rekey_paper(
                    self.store,
                    ref_id,
                    new_key,
                    reason=reason,
                    dry_run=dry,
                    kinds=(self.spec.kind,),
                ),
                deadline_s=REKEY_DEADLINE_S,
                label="rekey_paper",
            )
        except DeadlineExceeded as exc:
            raise BadInput(
                f"cite_key rekey of {self.spec.kind} id={ref_id} did not "
                f"finish within {REKEY_DEADLINE_S:.0f}s — the corpus mount "
                "or a DB lock is not answering (the worker thread may "
                "still complete the rename in the background)",
                next=(
                    f"{render_verb('get', self.spec.kind, id=str(ref_id))} to check "
                    "the handle; retry the edit if it is unchanged"
                ),
            ) from exc
        return Response(body=body)

    def _enqueue_pdf_attach(
        self,
        *,
        donor_id: int | None,
        tgt_id: int,
        sha: str,
        reason: str,
    ) -> Any:
        """Queue the ``pdf_attach`` job — the doors' deferred identity
        gate (gr517423 slice 5). Returns the put response."""
        from precis.workers.job_types import pdf_attach

        hub = self.hub if self.hub is not None else Hub(store=self.store)
        return hub.sibling("job").put(
            job_type=pdf_attach.JOB_TYPE,
            executor="job_inproc",
            parent_id=tgt_id,
            params={
                "target_ref_id": tgt_id,
                "donor_ref_id": donor_id,
                "pdf_sha256": sha,
                "reason": reason,
            },
            idem_key=pdf_attach.idem_key(tgt_id, sha),
        )

    def _enqueue_reextract(self, *, tgt_id: int, sha: str, reason: str) -> Any:
        """Queue the slice-4 ``paper_reextract`` after a pdf move —
        the moved file becomes the target's body."""
        from precis.workers.job_types import paper_reextract

        hub = self.hub if self.hub is not None else Hub(store=self.store)
        return hub.sibling("job").put(
            job_type=paper_reextract.JOB_TYPE,
            executor="job_inproc",
            parent_id=tgt_id,
            params={
                "ref_id": tgt_id,
                "pdf_sha256": sha,
                "reason": reason,
            },
            idem_key=paper_reextract.idem_key(tgt_id, sha),
        )

    def _move_pdf_to(
        self,
        id: str | int,
        target: Any,
        *,
        reason: str,
        dry: bool,
        pdf_sha256: Any = None,
    ) -> Response:
        """``edit(args={'move_pdf_to': <target>})`` — re-home a stored
        pdf from a bodiless donor to a bodiless target (gr517423 slice 5).

        The wrong-paper repair's pdf leg: a file parked on the wrong
        record whose body already went (a ``keep_pdf`` drop, a dedup
        fold) moves onto the ref it actually belongs to. A donor still
        holding a body refuses toward ``move_body_to`` — body and pdf
        move together there. The target must be live, bodiless and
        pdf-less. Before any write the file is identity-checked against
        the target's title/DOI — from the donor's stored page-1-3 chunk
        text when it exists, else deferred to a ``pdf_attach`` job that
        reads the file's leading pages on a corpus host. On a
        ``doi``/``title`` verdict the pointer, identifier row and
        ``pdf_moved`` events land in one transaction and a
        ``paper_reextract`` job is queued so the moved file becomes the
        target's body. ``args['pdf_sha256']`` names the file when the
        donor is attached to several.
        """
        from precis.ingest import body_ops, paper_dump, pdf_migrate
        from precis.ingest.paper_hygiene import _identity_title

        kind = self.spec.kind
        donor, donor_h = self._require_live_body_ref(id, "move_pdf_to")
        self._require_reason(reason, "move_pdf_to", kind, donor_h, arg="pa<M>")
        tgt_raw = "" if target is None else str(target).strip()
        tgt = self._resolve_ref_incl_retired(tgt_raw) if tgt_raw else None
        if tgt is None:
            raise BadInput(
                f"move_pdf_to={tgt_raw!r} resolves to no {kind} ref",
                next=f"{render_verb('search', kind, q='...')} for the live "
                "target's pa<id> or slug",
            )
        tgt_h = _pa(tgt)
        if tgt.id == donor.id:
            raise BadInput(
                "move_pdf_to names the record itself",
                next="pass the other live ref the pdf belongs to",
            )
        if tgt.retired_at is not None:
            chain_end = self.store.follow_supersede(tgt.id)
            if chain_end is not None:
                end_h = handle_registry.format_handle(tgt.kind, chain_end)
                raise BadInput(
                    f"{tgt_h} is itself merged into {end_h} — a move must "
                    "land on a live ref",
                    next=f"{render_verb('edit', kind, id=str(donor_h), args={'move_pdf_to': str(end_h), 'reason': str(reason)})}",
                )
            raise BadInput(
                f"{tgt_h} is deleted (retired, no survivor) — a move must "
                "land on a live ref",
                next=f"{render_verb('search', kind, q='...')} for a live target",
            )
        named = None if pdf_sha256 is None else str(pdf_sha256).strip() or None
        with self.store.pool.connection() as conn:
            src_probe = body_ops.probe_body(conn, donor.id)
            tgt_probe = body_ops.probe_body(conn, tgt.id)
            undo = paper_dump.undo_line(conn, donor.id, donor_h)
            pointer, id_shas = body_ops._attached_pdf_shas(conn, donor.id)
            attached = sorted({*id_shas, *([pointer] if pointer else [])})
            if src_probe.chunks:
                raise BadInput(
                    f"{donor_h} still holds {src_probe.chunks} body chunk(s) "
                    "— body and pdf move together",
                    next=f"move the whole body instead: {render_verb('edit', kind, id=str(donor_h), args={'move_body_to': str(tgt_h), 'reason': str(reason)})}",
                )
            if attached:
                self._pdf_target_ready(tgt_probe, tgt_h, kind)
                sha, _switch = body_ops.resolve_kept_pdf(conn, donor.id, named=named)
                texts = pdf_migrate.leading_texts(conn, donor.id)
                _, tgt_doi = pdf_migrate.ref_identity(conn, tgt.id)
        if not attached:
            return Response(body=f"no change: {donor_h} holds no pdf to move.")
        verdict: str | None = None
        detail: str | None = None
        if texts:
            verdict, detail = pdf_migrate.target_gate_verdict(
                texts, title=_identity_title(tgt.title), doi=tgt_doi
            )
            if verdict == "mismatch":
                raise BadInput(
                    f"the stored pages do not look like {tgt_h}: {detail or '-'}",
                    next="judge the refs again — if the file really is "
                    f"{tgt_h}'s, its title/doi needs repair first: "
                    f"{render_verb('edit', kind, id=tgt_h, title='<title>')} "
                    f"or {render_verb('edit', kind, id=tgt_h, doi='<doi>')}",
                )
            if verdict == "unchecked":
                raise BadInput(
                    f"{tgt_h} has neither title words nor a DOI to check "
                    f"{donor_h}'s pdf against",
                    next=f"repair the target's metadata first: "
                    f"{render_verb('edit', kind, id=tgt_h, title='<title>')} "
                    f"or {render_verb('edit', kind, id=tgt_h, doi='<doi>')}, "
                    "then re-run the move",
                )
        if dry:
            gate_note = (
                f"identity verdict {verdict} (from {donor_h}'s stored page-1-3 chunks)"
                if verdict is not None
                else "identity check DEFERRED to a pdf_attach job — no "
                "stored chunks on pages 1-3 to judge against here"
            )
            return Response(
                body=(
                    f"DRY RUN (no write) - would move pdf {sha} from "
                    f"{donor_h} to {tgt_h}: {gate_note}; the move "
                    f"clears {donor_h}'s pdf_sha256/pdf_pages/pdf_role, "
                    "re-homes the pdf_sha256 identifier row, sets "
                    f"{tgt_h}'s pointer, journals 'pdf_moved' on both "
                    "refs and queues paper_reextract for the target."
                    f"\n\n{undo}"
                )
            )
        if verdict is None:
            resp = self._enqueue_pdf_attach(
                donor_id=donor.id, tgt_id=tgt.id, sha=sha, reason=reason
            )
            state = "already queued" if getattr(resp, "reused", False) else "queued"
            return Response(
                body=(
                    f"{state}: pdf_attach job id={resp.ref_id} to "
                    f"identity-check and move pdf {sha} from {donor_h} "
                    f"to {tgt_h} — the file's leading pages are read on "
                    "a worker (no stored chunks on pages 1-3 here). "
                    f"{_paper_job_follow_up(resp.ref_id)} "
                    "The outcome lands on the target's meta.pdf_attach."
                )
            )
        with _body_op_tx(self.store, "move_pdf_to") as conn:
            # TOCTOU, same shape as _move_body_to: lock both ref rows in
            # ref_id order, then re-verify everything the probes proved.
            locked = {
                int(r[0]): r
                for r in conn.execute(
                    "SELECT ref_id, pdf_sha256, retired_at, "
                    "       meta->>'superseded_by' "
                    "FROM refs WHERE ref_id = ANY(%s) "
                    "ORDER BY ref_id FOR NO KEY UPDATE",
                    ([donor.id, tgt.id],),
                )
            }
            for ref_id, handle in ((donor.id, donor_h), (tgt.id, tgt_h)):
                row = locked.get(ref_id)
                if row is None or row[2] is not None or row[3] is not None:
                    raise BadInput(
                        f"{handle} was retired or merged since the check — "
                        "a pdf move needs both refs live",
                        next=f"re-resolve and retry: {render_verb('edit', kind, id=str(donor_h), args={'move_pdf_to': '<live target>', 'reason': str(reason)})}",
                    )
            if conn.execute(
                "SELECT 1 FROM chunks WHERE ref_id = %s AND ord >= 0 "
                "AND retired_at IS NULL LIMIT 1",
                (donor.id,),
            ).fetchone():
                raise BadInput(
                    f"{donor_h} gained a body since the check — body "
                    "and pdf move together",
                    next=f"move the whole body instead: {render_verb('edit', kind, id=str(donor_h), args={'move_body_to': str(tgt_h), 'reason': str(reason)})}",
                )
            if (
                locked[tgt.id][1] is not None
                or conn.execute(
                    "SELECT 1 FROM chunks WHERE ref_id = %s AND ord >= 0 "
                    "AND retired_at IS NULL LIMIT 1",
                    (tgt.id,),
                ).fetchone()
            ):
                raise BadInput(
                    f"{tgt_h} gained a body or pdf since the check — "
                    "a pdf move lands only on a bodiless, pdf-less ref",
                    next=f"re-extract from its own pdf: "
                    f"{render_verb('edit', kind, id=tgt_h, args={'reextract': True, 'reason': '<why>'})}",
                )
            pdf_migrate.apply_pdf_move(
                conn,
                store=self.store,
                sha=sha,
                target_id=tgt.id,
                donor_id=donor.id,
                verdict=verdict,
                reason=reason,
                source="agent",
            )
        job = self._enqueue_reextract(tgt_id=tgt.id, sha=sha, reason=reason)
        return Response(
            body=(
                f"moved pdf {sha} from {donor_h} to {tgt_h} (verdict "
                f"{verdict}): {donor_h}'s pointer cleared, the "
                "pdf_sha256 identifier row re-homed, 'pdf_moved' "
                f"ref_events on both refs; paper_reextract "
                f"{'reused' if getattr(job, 'reused', False) else 'queued'} "
                f"(job id={job.ref_id}) to extract the target's body "
                f"from the moved file."
            )
        )

    def _attach_pdf(
        self, id: str | int, sha_value: Any, *, reason: str, dry: bool
    ) -> Response:
        """``edit(args={'attach_pdf': '<sha>'})`` — adopt an orphan
        ``pdfs`` row (gr517423 slice 5).

        ``drop_body`` leaves exactly such orphans: the corpus holds the
        file but no live ref points at it. The target must be live,
        bodiless and pdf-less; a sha a live ref owns refuses naming the
        owner (``move_pdf_to`` is the re-home door). The identity gate
        always defers to the ``pdf_attach`` job — an orphan sha has no
        donor chunks to judge against, and the file's leading pages are
        read on a corpus host. On a ``doi``/``title`` verdict the job
        sets the pointer + identifier row, journals ``pdf_moved`` and
        queues ``paper_reextract``.
        """
        from precis.ingest import body_ops, paper_dump, pdf_migrate

        kind = self.spec.kind
        tgt, tgt_h = self._require_live_body_ref(id, "attach_pdf")
        self._require_reason(reason, "attach_pdf", kind, tgt_h, arg="<sha>")
        sha = "" if sha_value is None else str(sha_value).strip().lower()
        if not sha:
            raise BadInput(
                "attach_pdf needs a sha to adopt",
                next=f"{render_verb('edit', kind, id=str(tgt_h), args={'attach_pdf': '<sha>', 'reason': '<why>'})}",
            )
        with self.store.pool.connection() as conn:
            tgt_probe = body_ops.probe_body(conn, tgt.id)
            self._pdf_target_ready(tgt_probe, tgt_h, kind)
            owner = pdf_migrate.live_pdf_sha_owner(conn, sha)
            if owner is not None and owner != tgt.id:
                owner_h = handle_registry.format_handle(kind, owner)
                raise BadInput(
                    f"pdf {sha} already belongs to live {owner_h} — "
                    "attach_pdf only adopts orphans",
                    next=f"re-home it instead: {render_verb('edit', kind, id=str(owner_h), args={'move_pdf_to': str(tgt_h), 'reason': str(reason)})}",
                )
            has_pdfs_row = (
                conn.execute(
                    "SELECT 1 FROM pdfs WHERE pdf_sha256 = %s", (sha,)
                ).fetchone()
                is not None
            )
            undo = paper_dump.undo_line(conn, tgt.id, tgt_h)
        if not has_pdfs_row:
            raise BadInput(
                f"the corpus holds no pdfs row for {sha} — attach_pdf "
                "adopts a stored file, it does not fetch one",
                next=f"attach by URL instead: {render_verb('put', kind, id=str(tgt_h), pdf_url='https://…/x.pdf')}",
            )
        if dry:
            return Response(
                body=(
                    f"DRY RUN (no write) - would queue pdf_attach to "
                    f"adopt pdf {sha} onto {tgt_h}: the job reads the "
                    "file's leading pages, applies only on a doi/title "
                    "verdict (sets the pointer, re-homes the identifier "
                    "row, journals 'pdf_moved') and queues "
                    "paper_reextract for the body.\n\n"
                    f"{undo}"
                )
            )
        resp = self._enqueue_pdf_attach(
            donor_id=None, tgt_id=tgt.id, sha=sha, reason=reason
        )
        state = "already queued" if getattr(resp, "reused", False) else "queued"
        return Response(
            body=(
                f"{state}: pdf_attach job id={resp.ref_id} to "
                f"identity-check and attach pdf {sha} onto {tgt_h} — "
                "the file's leading pages are read on a worker. "
                f"{_paper_job_follow_up(resp.ref_id)} "
                "The outcome lands on the ref's meta.pdf_attach."
            )
        )

    def _pdf_pointer(
        self, id: str | int, sha_value: Any, *, reason: str, dry: bool
    ) -> Response:
        """``edit(args={'pdf_pointer': '<sha>'})`` — re-point
        ``refs.pdf_sha256`` at another ``pdf_sha256`` identifier the
        same ref already carries (gr548255).

        The repair for a pointer left on the wrong file while the body
        is right: a ``split_body`` re-homed every ``pdf_sha256`` row to
        the minted ref, so the new ref held the split-off body while
        its pointer still named the *donor's* file —
        ``move_identifier_to`` refuses the pointer row ("the identifier
        row moves with the file") and ``move_pdf_to`` refuses a donor
        holding a body, so nothing could re-seat it. Naming a sha the
        ref's own ``pdf_sha256`` identifier rows claim moves only the
        pointer — no body change, no re-extract — and clears
        ``pdf_pages`` (the stored span was measured on the old file's
        extraction; ``pdf_role`` stays — the ref's attachment didn't
        change role). The old pointer's identifier row stays and is now
        an ordinary row ``move_identifier_to`` can re-home.

        Refusals: a sha the ref's identifier rows don't hold (the door
        re-seats an attachment — ``attach_pdf`` adopts a corpus orphan
        instead) and a held sha with no ``pdfs`` row
        (``refs.pdf_sha256`` FKs to ``pdfs`` — the pointer would
        dangle). Naming the current pointer is a no-change ack. A
        ``pdf_repointed`` ref_event carries the reason and both shas.
        """
        from precis.ingest import body_ops, paper_dump

        kind = self.spec.kind
        ref, handle = self._require_live_body_ref(id, "pdf_pointer")
        self._require_reason(reason, "pdf_pointer", kind, handle, arg="<sha>")
        sha = "" if sha_value is None else str(sha_value).strip().lower()
        if not sha:
            raise BadInput(
                "pdf_pointer needs the sha to point at",
                next=f"{render_verb('edit', kind, id=str(handle), args={'pdf_pointer': '<sha>', 'reason': '<why>'})}",
            )
        with self.store.pool.connection() as conn:
            pointer, id_shas = body_ops._attached_pdf_shas(conn, ref.id)
            has_pdfs_row = (
                conn.execute(
                    "SELECT 1 FROM pdfs WHERE pdf_sha256 = %s", (sha,)
                ).fetchone()
                is not None
            )
            undo = paper_dump.undo_line(conn, ref.id, handle)
        held = {s.lower() for s in id_shas}
        if pointer is not None and sha == pointer.lower():
            return Response(
                body=f"no change: {handle}'s pdf pointer already names {sha}."
            )
        if sha not in held:
            raise BadInput(
                f"{handle} has no pdf_sha256={sha!r} identifier row — "
                "pdf_pointer only re-seats a file the ref already "
                "claims, it does not attach a new one",
                next=(
                    f"{handle} holds pdf_sha256: {', '.join(sorted(held))} "
                    "— pass one of those"
                    if held
                    else f"attach the file first: {render_verb('edit', kind, id=str(handle), args={'attach_pdf': str(sha), 'reason': str(reason)})}"
                ),
            )
        if not has_pdfs_row:
            raise BadInput(
                f"pdf_sha256={sha!r} is on {handle} but the corpus holds "
                "no pdfs row for it — the pointer would dangle",
                next="re-fetch the file first, or point at a held sha "
                f"the corpus stores ({', '.join(sorted(held))})",
            )
        if dry:
            return Response(
                body=(
                    f"DRY RUN (no write) - would re-point {handle}'s "
                    f"pdf_sha256 {pointer or 'NULL'} → {sha} "
                    "(pdf_pages cleared — the stored span was measured "
                    "on the old file); body, identifier rows and "
                    "pdf_role untouched, no re-extract queued; a "
                    "'pdf_repointed' ref_event logged.\n\n"
                    f"{undo}"
                )
            )
        with self.store.tx() as conn:
            # Same TOCTOU pin as the other doors: lock the ref row and
            # re-verify liveness + the row's ownership — a concurrent
            # move_identifier_to could take the sha between the check
            # and the write.
            row = conn.execute(
                "SELECT pdf_sha256, retired_at, meta->>'superseded_by' "
                "FROM refs WHERE ref_id = %s FOR NO KEY UPDATE",
                (ref.id,),
            ).fetchone()
            if row is None or row[1] is not None or row[2] is not None:
                raise BadInput(
                    f"{handle} was retired or merged since the check — "
                    "a re-point needs a live ref",
                    next=f"re-resolve and retry: {render_verb('edit', kind, id='<live ref>', args={'pdf_pointer': str(sha), 'reason': str(reason)})}",
                )
            if (
                conn.execute(
                    "SELECT 1 FROM ref_identifiers WHERE ref_id = %s "
                    "AND id_kind = 'pdf_sha256' AND lower(id_value) = %s",
                    (ref.id, sha),
                ).fetchone()
                is None
            ):
                raise BadInput(
                    f"{handle}'s pdf_sha256={sha!r} row was removed "
                    "between the check and the write — nothing moved",
                    next="re-list the ref's identifiers and retry if "
                    "the row is really still there",
                )
            conn.execute(
                "UPDATE refs SET pdf_sha256 = %s, pdf_pages = NULL, "
                "updated_at = now() WHERE ref_id = %s",
                (sha, ref.id),
            )
            self.store.append_event(
                ref.id,
                source="agent",
                event="pdf_repointed",
                payload={"reason": reason, "from": pointer, "to": sha},
                conn=conn,
            )
        old = (
            f" {pointer}'s identifier row is now an ordinary row — "
            "re-home it with args={'move_identifier_to': {'scheme': "
            "'pdf_sha256', 'value': "
            f"'{pointer}', 'to': '<ref>'}} if it belongs elsewhere."
            if pointer
            else ""
        )
        return Response(
            body=(
                f"re-pointed {handle}'s pdf_sha256 {pointer or 'NULL'} → "
                f"{sha}: pdf_pages cleared (the span was measured on "
                "the old file); body, identifier rows and pdf_role "
                "untouched, no re-extract queued; ref_event "
                f"'pdf_repointed' logged.{old}"
            )
        )

    def _split_body(
        self, id: str | int, spec: Any, *, reason: str, dry: bool
    ) -> Response:
        """``edit(args={'split_body': {…}})`` — mint a new paper ref that
        takes this ref's body (gr514995).

        The class-c repair door: the body is a different work than the
        record's metadata describes, so it gets its own ref — caller
        metadata (``title`` required; ``year``/``authors``/``journal``/
        ``doi`` optional) mints it, then the same move primitive hands
        the body over. The donor keeps its metadata and ends a live
        stub. A ``doi`` already held by a live ref refuses naming that
        ref — that is the ``move_body_to`` case, not a mint.
        """
        from precis.identity import _byline_key_word, _title_key_word
        from precis.ingest import body_ops, paper_dump

        kind = self.spec.kind
        donor, donor_h = self._require_live_body_ref(id, "split_body")
        self._require_reason(reason, "split_body", kind, donor_h, arg="{'title': …}")
        if not isinstance(spec, dict):
            raise BadInput(
                "args['split_body'] takes a metadata dict — "
                "{'title': …, 'year': …, 'authors': […], 'journal': …, 'doi': …}",
                next=f"{render_verb('edit', kind, id=str(donor_h), args={'split_body': {'title': "<the body's real title>"}, 'reason': '<why>'})}",
            )
        new_title = spec.get("title")
        if not isinstance(new_title, str) or not new_title.strip():
            raise BadInput(
                "split_body needs a 'title' — the minted ref's title",
                next=f"{render_verb('edit', kind, id=str(donor_h), args={'split_body': {'title': "<the body's real title>"}, 'reason': '<why>'})}",
            )
        new_title = new_title.strip()
        new_year = spec.get("year")
        if new_year is not None and not isinstance(new_year, int):
            raise BadInput(
                f"split_body 'year' must be an int, got {new_year!r}",
                next="pass the body's real publication year, or omit it",
            )
        new_authors = (
            normalize_authors(spec["authors"]) if spec.get("authors") else None
        )
        new_journal = spec.get("journal")
        if new_journal is not None and not str(new_journal).strip():
            new_journal = None
        new_doi = spec.get("doi")
        if new_doi is not None and not str(new_doi).strip():
            new_doi = None
        if new_doi:
            owner = self.store.find_ref_by_identifier("doi", str(new_doi), kind="paper")
            if owner is not None:
                owner_h = handle_registry.format_handle("paper", owner)
                raise BadInput(
                    f"split_body doi={str(new_doi).strip()!r} already belongs "
                    f"to {owner_h} — that is the move case, not a mint",
                    next=f"hand the body to that ref instead: "
                    f"{render_verb('edit', kind, id=str(donor_h), args={'move_body_to': str(owner_h), 'reason': str(reason)})}",
                )
        with self.store.pool.connection() as conn:
            probe = body_ops.probe_body(conn, donor.id)
            undo = paper_dump.undo_line(conn, donor.id, donor_h)
        _refuse_oversized_body(probe, "split_body", donor_h)
        if probe.is_stub:
            raise BadInput(
                f"{donor_h} holds no body and no PDF — nothing to split off",
                next=f"to mint the other work as a stub instead: "
                f"{render_verb('put', kind, title='<title>', doi='<doi>')}",
            )
        if dry:
            return Response(
                body=(
                    f"DRY RUN (no write) - would mint a new {kind} ref "
                    f"{new_title!r} (year={new_year}, "
                    f"authors={len(new_authors or [])}, "
                    f"journal={new_journal!r}, doi={new_doi!r}) taking "
                    f"{donor_h}'s body: {probe.chunks} chunk(s) + "
                    f"{probe.embeddings} embedding row(s)"
                    f"{', pdf moved' if probe.pdf else ''}, "
                    f"{probe.chunk_links} chunk link(s) re-pointed"
                    f"{_links_removed_note(probe)}; "
                    f"{donor_h} keeps its metadata and ends a live stub; "
                    "'body_split' / 'body_moved' ref_events logged.\n\n"
                    f"{undo}"
                )
            )
        with _body_op_tx(self.store, "split_body") as conn:
            # The probe ran outside the tx — pin the donor row (dedup's
            # FOR NO KEY UPDATE pattern) and re-verify it is still live
            # and still carries the body before minting off it.
            row = conn.execute(
                "SELECT pdf_sha256, retired_at, meta->>'superseded_by' "
                "FROM refs WHERE ref_id = %s FOR NO KEY UPDATE",
                (donor.id,),
            ).fetchone()
            if row is None or row[1] is not None or row[2] is not None:
                raise BadInput(
                    f"{donor_h} was retired or merged since the check — "
                    "a split needs a live donor",
                    next=f"re-resolve and retry: {render_verb('edit', kind, id='<live ref>', args={'split_body': {'title': str(new_title)}, 'reason': str(reason)})}",
                )
            if (
                not conn.execute(
                    "SELECT 1 FROM chunks WHERE ref_id = %s AND ord >= 0 LIMIT 1",
                    (donor.id,),
                ).fetchone()
                and row[0] is None
            ):
                raise BadInput(
                    f"{donor_h} lost its body since the check — nothing to split off",
                    next="re-resolve the donor and retry",
                )
            key_authors = new_authors
            if not _byline_key_word(key_authors):
                key_authors = [{"family": _title_key_word(new_title) or "anon"}]
            slug = self.store.suggest_cite_key(key_authors, new_year, conn=conn)
            meta: dict[str, Any] = {"set_by": "edit"}
            if new_journal:
                meta["journal"] = str(new_journal).strip()
            new_ref = self.store.insert_ref(
                kind="paper",
                slug=slug,
                title=new_title,
                authors=new_authors,
                year=new_year,
                provider="manual",
                meta=meta,
                authors_source="human",
                conn=conn,
            )
            if new_doi:
                self.store.set_ref_identifier(
                    new_ref.id, "doi", str(new_doi), source="edit", conn=conn
                )
            report = body_ops.move_body(
                src_ref_id=donor.id, dst_ref_id=new_ref.id, conn=conn
            )
            cards = body_ops.ensure_paper_cards(conn, new_ref.id)
            payload = {
                "reason": reason,
                "body_chunks": report.chunks,
                "retired_chunks": report.retired_chunks,
                "embeddings": report.embeddings,
                "chunk_links_repointed": report.chunk_links,
                "chunk_links_removed": report.chunk_links_removed,
                "pdf_moved": report.pdf,
                "identifiers_moved": report.identifiers,
                "cards_written": cards,
            }
            self.store.append_event(
                donor.id,
                source="agent",
                event="body_split",
                payload={**payload, "new_ref_id": new_ref.id},
                conn=conn,
            )
            self.store.append_event(
                new_ref.id,
                source="agent",
                event="body_moved",
                payload={**payload, "moved_from": donor.id, "via": "body_split"},
                conn=conn,
            )
        new_h = _pa(new_ref)
        return Response(
            body=(
                f"split {donor_h}: minted {new_h} {new_title!r} and moved "
                f"the body over ({report.chunks} chunk(s) + "
                f"{report.embeddings} embedding row(s)"
                f"{', pdf moved' if report.pdf else ''}, "
                f"{report.chunk_links} chunk link(s) re-pointed"
                f"{_links_removed_note(report)}); "
                f"{donor_h} kept its metadata and is now a live stub "
                "(ref_events 'body_split' / 'body_moved' logged)."
            )
        )

    def _clear_abstract(self, id: str | int, *, reason: str, dry: bool) -> Response:
        """``edit(args={'clear_abstract': True})`` — remove a junk
        abstract (gr514995).

        ``meta.abstract`` is deleted outright and the ``card_abstract``
        chunk (the ``ord < 0`` search card a bad abstract pollutes, e.g.
        extraction junk like ``'Nasl. z nasl. zaslona.'``) goes with it;
        ``card_combined`` is rebuilt by ``rewrite_cards`` without the
        abstract so semantic search stops matching the junk text. A
        later enrichment may re-fill the abstract — the event log is the
        audit of why it was removed.
        """
        from precis.ingest import paper_dump

        kind = self.spec.kind
        ref, handle = self._require_live_body_ref(id, "clear_abstract")
        self._require_reason(reason, "clear_abstract", kind, handle)
        with self.store.pool.connection() as conn:
            meta_abstract = (ref.meta or {}).get("abstract")
            undo = paper_dump.undo_line(conn, ref.id, handle)
            card = conn.execute(
                "SELECT count(*) FROM chunks WHERE ref_id = %s "
                "AND chunk_kind = 'card_abstract' AND retired_at IS NULL",
                (ref.id,),
            ).fetchone()
        has_meta = isinstance(meta_abstract, str) and bool(meta_abstract.strip())
        n_card = int(card[0]) if card else 0
        if not has_meta and not n_card:
            return Response(
                body=f"no change: {handle} carries no meta.abstract and no "
                "card_abstract chunk."
            )
        if dry:
            return Response(
                body=(
                    f"DRY RUN (no write) - would clear {handle}'s abstract: "
                    f"meta.abstract {'removed' if has_meta else 'already absent'}, "
                    f"{n_card} card_abstract chunk(s) deleted, card_combined "
                    "rebuilt without it; an 'abstract_cleared' ref_event "
                    f"logged.\n\n{undo}"
                )
            )
        with _body_op_tx(self.store, "clear_abstract") as conn:
            if has_meta:
                conn.execute(
                    "UPDATE refs SET meta = meta - 'abstract', "
                    "updated_at = now() WHERE ref_id = %s",
                    (ref.id,),
                )
            conn.execute(
                "DELETE FROM chunks WHERE ref_id = %s AND "
                "chunk_kind = 'card_abstract' AND retired_at IS NULL",
                (ref.id,),
            )
            fresh = conn.execute(
                "SELECT title, authors, meta FROM refs WHERE ref_id = %s",
                (ref.id,),
            ).fetchone()
            assert fresh is not None
            meta = fresh[2] if isinstance(fresh[2], dict) else {}
            kw = meta.get("keywords", [])
            rewrite_cards(
                conn,
                ref.id,
                title=fresh[0] or "",
                author_names=_shared_author_names(fresh[1] or []),
                abstract="",
                keywords=list(kw) if isinstance(kw, list) else [],
            )
            self.store.append_event(
                ref.id,
                source="agent",
                event="abstract_cleared",
                payload={
                    "reason": reason,
                    "had_meta_abstract": has_meta,
                    "card_abstract_removed": n_card,
                },
                conn=conn,
            )
        return Response(
            body=(
                f"cleared {handle}'s abstract: meta.abstract "
                f"{'removed' if has_meta else 'was absent'}, {n_card} "
                "card_abstract chunk(s) deleted, card_combined rebuilt "
                "(ref_event 'abstract_cleared' logged)."
            )
        )

    def _clear_fields(
        self, id: str | int, spec: Any, *, reason: str, dry: bool
    ) -> Response:
        """``edit(args={'clear': ['authors','year']})`` — blank a
        first-class bibliographic column (gr548255).

        The converted-datasheet repair: a ``convert_to`` flip keeps the
        donor paper's byline and year on the new datasheet, and no
        field-level spelling can remove them — blank means "keep" for
        every edit field, ``authors=[]`` reads as "set an empty byline"
        and ``year`` has no empty value through the edit schema
        (``int | None``). Same shape as the ``clear_abstract``
        precedent: removal lives behind a reasoned door. ``authors``
        wipes ``refs.authors`` plus every ``paper_authors`` row (a
        converted paper may still carry them — ``set_paper_authors``
        no-ops on non-paper kinds, so they would otherwise linger) and
        drops the ``meta.authors_source`` provenance stamp that named
        the wiped byline's tier; the ``card_*`` chunks rebuild so the
        wrong names stop matching search. ``year`` writes NULL. A
        ``metadata_cleared`` ref_event carries the reason and the
        cleared fields.
        """
        from precis.identity import is_byline_cite_key
        from precis.ingest import paper_dump

        def check_cite_key(ref: Ref) -> None:
            if (
                ref.kind == "paper"
                and ref.authors
                and is_byline_cite_key(ref.slug, ref.authors, ref.year)
            ):
                raise BadInput(
                    f"clearing {handle}'s byline would leave its derived cite_key stale",
                    next="set an explicit cite_key before clearing the byline",
                )

        kind = self.spec.kind
        ref, handle = self._require_live_body_ref(id, "clear")
        self._require_reason(reason, "clear", kind, handle, arg="['authors']")
        fields = (
            [spec]
            if isinstance(spec, str)
            else [str(f) for f in spec]
            if isinstance(spec, (list, tuple))
            else []
        )
        fields = [f.strip().lower() for f in fields]
        unknown = [f for f in fields if f not in _CLEARABLE_FIELDS]
        if not fields or unknown:
            raise BadInput(
                "args['clear'] takes a field name or a list of them"
                + (f" — {unknown[0]!r} is not clearable" if unknown else ""),
                options=sorted(_CLEARABLE_FIELDS),
                next=f"{render_verb('edit', kind, id=str(handle), args={'clear': ['authors', 'year'], 'reason': '<why>'})}",
            )
        want_authors = "authors" in fields
        want_year = "year" in fields
        with self.store.pool.connection() as conn:
            n_author_rows = int(
                (
                    conn.execute(
                        "SELECT count(*) FROM paper_authors WHERE ref_id = %s",
                        (ref.id,),
                    ).fetchone()
                    or (0,)
                )[0]
            )
            undo = paper_dump.undo_line(conn, ref.id, handle)
        has_authors = bool(ref.authors) or n_author_rows > 0
        has_year = ref.year is not None
        if (not want_authors or not has_authors) and (not want_year or not has_year):
            return Response(
                body=f"no change: {handle} already has "
                + " and ".join(
                    part
                    for part in (
                        "no byline" if want_authors and not has_authors else "",
                        "no year" if want_year and not has_year else "",
                    )
                    if part
                )
                + "."
            )
        if want_authors:
            check_cite_key(ref)
        bits: list[str] = []
        if want_authors:
            bits.append(
                f"byline wiped ({n_author_rows} paper_authors row(s) + "
                "refs.authors, meta.authors_source dropped; card_* "
                "chunks rebuilt)"
                if has_authors
                else "byline already empty"
            )
        if want_year:
            bits.append(f"year {ref.year} → NULL" if has_year else "year already NULL")
        if dry:
            return Response(
                body=(
                    f"DRY RUN (no write) - would clear {handle}: "
                    + "; ".join(bits)
                    + "; a 'metadata_cleared' ref_event logged.\n\n"
                    + f"{undo}"
                )
            )
        with self.store.tx() as conn:
            # TOCTOU pin, same shape as the other doors: lock the ref
            # row and re-verify it stayed live since the check.
            row = conn.execute(
                "SELECT retired_at, meta->>'superseded_by' "
                "FROM refs WHERE ref_id = %s FOR NO KEY UPDATE",
                (ref.id,),
            ).fetchone()
            if row is None or row[0] is not None or row[1] is not None:
                raise BadInput(
                    f"{handle} was retired or merged since the check — "
                    "a clear needs a live ref",
                    next=f"re-resolve and retry: {render_verb('edit', kind, id='<live ref>', args={'clear': fields, 'reason': str(reason)})}",
                )
            cleared: list[str] = []
            if want_authors and has_authors:
                check_cite_key(
                    self.store.fetch_refs_by_ids([ref.id], conn=conn)[ref.id]
                )
                conn.execute("DELETE FROM paper_authors WHERE ref_id = %s", (ref.id,))
                conn.execute(
                    "UPDATE refs SET authors = '[]'::jsonb, "
                    "meta = meta - 'authors_source', updated_at = now() "
                    "WHERE ref_id = %s",
                    (ref.id,),
                )
                cleared.append("authors")
                fresh = conn.execute(
                    "SELECT title, meta FROM refs WHERE ref_id = %s",
                    (ref.id,),
                ).fetchone()
                assert fresh is not None
                meta = fresh[1] if isinstance(fresh[1], dict) else {}
                kw = meta.get("keywords", [])
                rewrite_cards(
                    conn,
                    ref.id,
                    title=fresh[0] or "",
                    author_names=[],
                    abstract=meta.get("abstract", "")
                    if isinstance(meta.get("abstract"), str)
                    else "",
                    keywords=list(kw) if isinstance(kw, list) else [],
                )
            if want_year and has_year:
                conn.execute(
                    "UPDATE refs SET year = NULL, updated_at = now() WHERE ref_id = %s",
                    (ref.id,),
                )
                cleared.append("year")
            self.store.append_event(
                ref.id,
                source="agent",
                event="metadata_cleared",
                payload={
                    "reason": reason,
                    "cleared": cleared,
                    "paper_authors_removed": n_author_rows if want_authors else 0,
                    "year_was": ref.year if want_year else None,
                },
                conn=conn,
            )
        return Response(
            body=(
                f"cleared {handle}: "
                + "; ".join(bits)
                + " (ref_event 'metadata_cleared' logged)."
            )
        )

    def _convert_to(
        self,
        id: str | int,
        target: Any,
        *,
        subtype: Any,
        reason: str,
        dry: bool,
    ) -> Response:
        """Convert a misfiled paper to a datasheet or presentation.

        ``pres`` uses :meth:`_convert_to_pres`: new page-faithful chunks,
        a retired paper and the existing supersede redirect. It carries
        ref links (single-page chunk anchors/evidence pins re-point to slides) and the
        same eligible ref-tag namespaces as datasheet conversion, plus
        subtype:slides. Ambiguous/collapsing anchors refuse. Historical
        chunks and chunk tags stay on the tombstone; embeddings are not
        copied onto different text.

        The datasheet/manual misfiled as a paper: the ``refs.kind``
        column flips and every ``ref_id``-keyed row follows untouched —
        body chunks, embeddings (the ``chunk_embeddings.kind`` denorm
        re-stamps), links incl. chunk anchors, identifiers, the pdf
        pointer, authors and trust stamps. The cite_key slug keeps
        resolving under the new kind; the computed handle re-mints
        (``pa<id>`` → ``da<id>`` — the code encodes the kind, and the old
        handle redirects through the ``converted_from_kind`` stamp).
        ``args['subtype']`` picks the datasheet sub-genre
        (:data:`precis.ingest.kind_convert.DATASHEET_SUBTYPES`,
        default ``'datasheet'``); ``meta.subtype`` + a
        ``converted_from_kind`` stamp are written. Paper-only ref tags
        (categorizer axes + ``DREAM``) are stripped in the same
        transaction (each stripped axis's ``<NS>CASCADE`` sweep marker
        goes with it); the dry run lists them. A kind flip is semantic
        under the 0214 guard: v0 trust stamps carry, a v1 ref is
        restamped ``<caller origin>/hunch`` (the dry run names this).
        One transaction.

        Refuses with ``next=`` when the target can't hold something:
        an SI record, a paper with live SI children, or a link whose
        relation's endpoint-kind constraint excludes the target.
        """
        from precis.ingest import kind_convert
        from precis.ingest.kind_convert import (
            CONVERT_TARGETS,
            DATASHEET_SUBTYPES,
        )

        kind = self.spec.kind
        if kind != "paper":
            raise BadInput(
                f"convert_to is supported only from the paper kind "
                f"(this door is the {kind} kind)",
                next="only a paper converts to a datasheet or pres — the reverse "
                "or other pairs need a migration decision first",
            )
        target_s = str(target or "").strip()
        if target_s not in CONVERT_TARGETS:
            raise BadInput(
                f"convert_to={target_s!r} unsupported — supported "
                "conversions are paper → datasheet or pres",
                next='create {"path": "paper/edit", "id": "<slug>", "convert_to": "datasheet", "args_reason": "<why>"}',
            )
        ref, handle = self._require_live_body_ref(id, "convert_to")
        self._require_reason(reason, "convert_to", kind, handle, arg=repr(target_s))
        if target_s == "pres":
            if str(subtype or "slides").strip() != "slides":
                raise BadInput(
                    "paper → pres extracts slides; subtype must be 'slides'",
                    next=f"{render_verb('edit', 'paper', id=str(handle), args={'convert_to': 'pres', 'reason': '<why>'})}",
                )
            return self._convert_to_pres(ref, handle, reason=reason, dry=dry)
        sub = str(subtype or "").strip() or "datasheet"
        if sub not in DATASHEET_SUBTYPES:
            raise BadInput(
                f"args['subtype']={sub!r} unknown; expected one of "
                f"{sorted(DATASHEET_SUBTYPES)}",
                next="args={'convert_to': 'datasheet', 'subtype': "
                "'app-note'|'errata'|'reference-manual', 'reason': '<why>'}",
            )
        with self.store.pool.connection() as conn:
            probe = kind_convert.probe_convert(conn, ref.id, target_s)
        self._convert_refuse(probe, handle, target_s)
        new_handle = handle_registry.format_handle(target_s, ref.id)
        if dry:
            return Response(
                body=(
                    f"DRY RUN (no write) - would convert {handle} "
                    f"paper → {target_s}: refs.kind flipped (1 row), "
                    f"meta.subtype='{sub}' + converted_from_kind stamped, "
                    f"{self._convert_kept(probe)}."
                    f"{self._convert_notes(probe)} a 'converted' "
                    f"ref_event logged. New handle {new_handle}; "
                    f"pa{ref.id} redirects to it (converted_from_kind "
                    f"stamp). The cite_key slug is kept as-is."
                )
            )
        with _body_op_tx(self.store, "convert_to") as conn:
            # Same TOCTOU pin as the body ops: probe ran outside the tx —
            # lock the ref FOR UPDATE (the kind column sits in
            # refs_ref_id_kind_key, so the flip upgrades the lock anyway)
            # and re-verify it is still a live paper, then re-probe:
            # an SI child or constrained link added between the outer
            # probe and the lock converts anyway otherwise.
            row = conn.execute(
                "SELECT kind, retired_at, meta->>'superseded_by' "
                "FROM refs WHERE ref_id = %s FOR UPDATE",
                (ref.id,),
            ).fetchone()
            if (
                row is None
                or row[0] != "paper"
                or row[1] is not None
                or row[2] is not None
            ):
                raise BadInput(
                    f"{handle} changed kind or was retired/merged since "
                    "the check — a convert needs a live paper",
                    next=f"re-resolve and retry: "
                    f"{render_verb('edit', 'paper', id=handle, args={'convert_to': 'datasheet', 'reason': '<why>'})}",
                )
            probe = kind_convert.probe_convert(conn, ref.id, target_s)
            self._convert_refuse(probe, handle, target_s)
            applied = kind_convert.apply_convert(
                conn, ref_id=ref.id, target=target_s, subtype=sub
            )
            self.store.append_event(
                ref.id,
                source="agent",
                event="converted",
                payload={
                    "reason": reason,
                    "from_kind": "paper",
                    "to_kind": target_s,
                    "subtype": sub,
                    "body_chunks": probe.chunks,
                    "retired_chunks": probe.retired_chunks,
                    "embeddings": applied["embedding_rows"],
                    "links": probe.links,
                    "chunk_links": probe.chunk_links,
                    "identifiers": probe.identifiers,
                    "authors": probe.authors,
                    "pdf_kept": probe.pdf,
                    "stripped_tags": applied["stripped_tags"],
                },
                conn=conn,
            )
        return Response(
            body=(
                f"converted {handle} → kind='{target_s}': "
                f"{self._convert_kept(probe)}.{self._convert_notes(probe)} "
                f"(ref_event 'converted' logged). Address it as "
                f"{render_verb('get', 'datasheet', id=str(ref.slug or new_handle))} "
                f"or {new_handle} — pa{ref.id} keeps resolving through "
                "the converted_from_kind redirect; the cite_key slug "
                "and every other identifier keep working."
            ),
            ref_id=ref.id,
        )

    def _convert_to_pres(
        self, ref: Ref, handle: str, *, reason: str, dry: bool
    ) -> Response:
        """Extract before writing; recheck and transfer ownership atomically.

        No filesystem writes: the new ref shares the existing held PDF.
        Ref/link/tag transfer policy lives in ``ingest.pres_convert``.
        """
        from precis.corpus_layout import corpus_roots_from_env, resolve_local_pdf
        from precis.ingest import kind_convert, pres_convert
        from precis.ingest import pres as pres_ingest

        retry = f"{render_verb('edit', 'paper', id=str(handle), args={'convert_to': 'pres', 'reason': '<why>'})}"
        with self.store.pool.connection() as conn:
            probe = kind_convert.probe_convert(conn, ref.id, "pres")
            pres_convert.plan_links(conn, ref.id)
            pres_convert.require_pdf_owner(conn, ref.id, ref.pdf_sha256)
            keys = conn.execute(
                "SELECT id_value FROM ref_identifiers WHERE ref_id = %s "
                "AND id_kind IN ('cite_key', 'cite_key_alias') ORDER BY id_value",
                (ref.id,),
            ).fetchall()
        self._convert_refuse(probe, handle, "pres")
        stored_path = (
            self.store.pdf_storage_path(ref.pdf_sha256) if ref.pdf_sha256 else None
        )
        path = (
            resolve_local_pdf(
                corpus_roots_from_env(), stored_path, [str(k[0]) for k in keys]
            )
            if ref.pdf_sha256
            else None
        )
        if path is None:
            raise BadInput(
                f"{handle} has no PDF available in local storage",
                next=f"restore or attach the paper's PDF, then {retry}",
            )
        try:
            pres = pres_ingest.extract_pres(
                path,
                slug_hint=ref.slug or handle,
                title_hint=ref.title or ref.slug or handle,
            )
        except FileNotFoundError as exc:
            raise BadInput(
                f"{handle}'s PDF is missing from storage",
                next=f"restore the PDF, then {retry}",
            ) from exc
        except Exception as exc:
            raise Upstream(
                f"could not extract slides from {handle}'s PDF; nothing was written",
                next=f"check that the stored PDF is readable, then {retry}",
            ) from exc
        if pres.pdf_sha256 != ref.pdf_sha256:
            raise BadInput(
                f"{handle}'s stored PDF does not match its recorded hash",
                next=f"restore the matching PDF or repair its attachment, then {retry}",
            )
        if dry:
            return Response(
                body=(
                    f"DRY RUN (no write) - would convert {handle} paper → pres: "
                    f"{len(pres.slides)} slide block(s), one per PDF page; "
                    "keep the PDF, transfer identifiers, links and eligible ref tags, "
                    f"add subtype:slides and retire {handle} with a redirect to a new pr handle. "
                    f"Paper-only tags omitted: {', '.join(probe.stripped_tags) or 'none'}. "
                    "Links and evidence pins anchored to paper chunks refuse "
                    "conversion, as do establishes/corroborates evidence edges; "
                    "compatible ref links carry over and are restamped."
                )
            )
        with _body_op_tx(self.store, "convert_to") as conn:
            row = conn.execute(
                "SELECT kind, retired_at, meta->>'superseded_by', pdf_sha256 "
                "FROM refs WHERE ref_id = %s FOR UPDATE",
                (ref.id,),
            ).fetchone()
            if (
                row is None
                or row[0] != "paper"
                or row[1] is not None
                or row[2] is not None
                or row[3] != pres.pdf_sha256
            ):
                raise BadInput(
                    f"{handle} changed kind, PDF or was retired/merged since the check",
                    next=f"re-resolve the live paper, then {retry}",
                )
            probe = kind_convert.probe_convert(conn, ref.id, "pres")
            self._convert_refuse(probe, handle, "pres")
            result = pres_convert.apply_pres_convert(
                self.store, conn, ref_id=ref.id, pres=pres
            )
            payload = {
                "reason": reason,
                "from_kind": "paper",
                "to_kind": "pres",
                "old_ref_id": ref.id,
                "new_ref_id": result.ref_id,
                "subtype": "slides",
                "body_chunks": result.n_slides,
                "pdf_kept": True,
                "links": probe.links,
                "chunk_links": probe.chunk_links,
                "identifiers": probe.identifiers,
                "stripped_tags": probe.stripped_tags,
            }
            self.store.append_event(
                ref.id,
                source="agent",
                event="converted",
                payload=payload,
                conn=conn,
            )
            self.store.append_event(
                result.ref_id,
                source="agent",
                event="converted",
                payload=payload,
                conn=conn,
            )
        new_handle = handle_registry.format_handle("pres", result.ref_id)
        return Response(
            body=(
                f"converted {handle} → {new_handle} (pres kind): "
                f"{result.n_slides} slide block(s), one per PDF page; PDF kept, "
                "identifiers, links and eligible ref tags transferred; subtype:slides added. "
                f"Paper-only tags omitted: {', '.join(probe.stripped_tags) or 'none'}. "
                "Links and evidence pins anchored to paper chunks refuse "
                "conversion, as do establishes/corroborates evidence edges; "
                "compatible ref links carried over and were restamped. "
                f"Retired {handle}; it redirects to {new_handle}. Original chunks remain "
                "on the retired paper; new slide embeddings are left for the worker "
                f"(ref_event 'converted' logged). {render_verb('get', 'pres', id=str(new_handle))}."
            ),
            ref_id=result.ref_id,
        )

    @staticmethod
    def _convert_refuse(probe: Any, handle: str, target: str) -> None:
        """Raise the convert refusals (with ``next=``) for a probe's
        flags — run on the outer probe AND the in-tx re-probe so a state
        change between them can't slip a refusal through."""
        if probe.is_supplement:
            raise BadInput(
                f"{handle} is an SI record — a {target} has no supplement parent",
                next="convert the parent paper instead, or unlink the "
                "part-of edge first",
            )
        if probe.si_children:
            raise BadInput(
                f"{handle} has {probe.si_children} supplement record(s) "
                "attached — converting the parent strands them",
                next="convert or merge the SI records first "
                '("merge_into": "<survivor>" / {\'drop_body\': True})',
            )
        if probe.violated_links:
            listing = ", ".join(
                f"link:{lid} rel='{rel}' ({side})"
                for lid, rel, side in probe.violated_links
            )
            raise BadInput(
                f"{handle} carries edge(s) a {target} cannot hold: {listing}; "
                "unlink them first",
                next="unlink them first — the relation's endpoint-kind "
                f"constraint excludes '{target}'",
            )

    @staticmethod
    def _convert_notes(probe: Any) -> str:
        """The trust-restamp + tag-strip trailer, built from whichever
        probe is authoritative for the reply — the outer probe for the
        dry run, the in-tx re-probe for the write ack."""
        trust = (
            " Trust stamp is v1 — the 0214 guard restamps it "
            "<caller origin>/hunch on write (a 'considered' stamp does "
            "not survive)."
            if probe.trust_write_version == 1
            else ""
        )
        strip = (
            f" Paper-only tags stripped: {', '.join(probe.stripped_tags)}."
            if probe.stripped_tags
            else ""
        )
        return f"{trust}{strip}"

    @staticmethod
    def _convert_kept(probe: Any) -> str:
        """The carried-over counts line shared by the dry run, the ack
        and the ref_event."""
        return (
            f"{probe.chunks} chunk(s)"
            + (f" (+{probe.retired_chunks} retired)" if probe.retired_chunks else "")
            + f", {probe.embedding_rows} embedding row(s), {probe.links} "
            f"link(s) ({probe.chunk_links} chunk-anchored), "
            f"{probe.identifiers} identifier(s), {probe.authors} author "
            f"row(s){', pdf' if probe.pdf else ''} kept"
        )

    def _drop_identifier(
        self, id: str | int, spec: Any, *, reason: str, dry: bool
    ) -> Response:
        """``edit(args={'drop_identifier': {'scheme': …, 'value': …}})`` —
        remove exactly one ``ref_identifiers`` row (gr513878).

        The surgical door ``doi=''``/``arxiv=''`` can't express: those
        clear *every* row of the scheme and stamp the human-cleared
        marker — wrong when a ref carries a bad value next to good ones
        (a merge that left the donor's pubmed/openalex/s2 rows on the
        survivor) and the scheme should stay open for a later correct
        write. One ``(scheme, value)`` row goes; the scheme's other
        rows stay, no cleared marker is stamped, and a displayed
        ``meta.doi``/``meta.arxiv`` ghost of the dropped value follows
        it out (re-pointed at a surviving row of the scheme, else
        removed — :meth:`Store.drop_ref_identifier`).
        """
        kind = self.spec.kind
        ref, handle = self._require_live_body_ref(id, "drop_identifier")
        self._require_reason(
            reason,
            "drop_identifier",
            kind,
            handle,
            arg="{'scheme': '<scheme>', 'value': '<value>'}",
        )
        if isinstance(spec, dict):
            scheme_raw, value_raw = spec.get("scheme"), spec.get("value")
        elif isinstance(spec, str) and ":" in spec:
            scheme_raw, value_raw = spec.split(":", 1)
        else:
            scheme_raw = value_raw = None
        scheme = str(scheme_raw or "").strip().lower()
        value = _normalise_identifier(scheme, str(value_raw or ""))
        if not scheme or not value:
            raise BadInput(
                "drop_identifier needs {'scheme': '<scheme>', 'value': "
                "'<value>'} — one identifier row per call",
                next=f"{render_verb('edit', kind, id=str(handle), args={'drop_identifier': {'scheme': 'pubmed', 'value': '24970080'}, 'reason': '<why>'})}",
            )
        if scheme == "cite_key":
            raise BadInput(
                "drop_identifier cannot remove a cite_key — a cite_key is "
                "the ref's handle, not an external identifier",
                next="to fold this record into another ref use "
                "args={'merge_into': '<survivor>', 'reason': '<why>'}",
            )
        # Content-derived ids are the body doors' to manage; dropping the
        # pointer's own pdf_sha256 row would orphan the attachment.
        if scheme in ("content_hash", "paper_id", "pub_id"):
            raise BadInput(
                f"drop_identifier can't remove {scheme}={value!r} — it is "
                "a content-derived id the body ops manage",
                next=f"{render_verb('edit', kind, id=str(handle), args={'drop_body': True, 'reason': '<why>'})}"
                " to drop the "
                "attachment too, 'keep_pdf': True to keep the file",
            )
        pointer = (ref.pdf_sha256 or "").strip() if ref.pdf_sha256 else ""
        if scheme == "pdf_sha256" and value == pointer.lower():
            raise BadInput(
                f"pdf_sha256={value!r} is {handle}'s pdf pointer — "
                "dropping its identifier row orphans the attachment",
                next=f"{render_verb('edit', kind, id=str(handle), args={'drop_body': True, 'reason': '<why>'})}"
                " to drop the pdf "
                "too, or 'keep_pdf': True to keep the file",
            )
        rows = self.store.list_ref_identifiers(ref.id)
        held = [v for s, v, _src in rows if s == scheme]
        # Rows may be stored non-canonical (mixed case) — the DELETE
        # matches lower(id_value), so the held check does too.
        if value not in {v.lower() for v in held}:
            raise BadInput(
                f"{handle} has no {scheme}={value!r} identifier row",
                next=(
                    f"{handle} holds {scheme}: {', '.join(held)} — pass "
                    "one of those as 'value'"
                    if held
                    else f"{render_verb('get', kind, id=str(handle))} lists the "
                    "identifiers it does hold"
                ),
            )
        remaining = [v for v in held if v.lower() != value]
        if dry:
            return Response(
                body=(
                    f"DRY RUN (no write) - would remove identifier "
                    f"{scheme}:{value} from {handle}; "
                    + (
                        f"{len(remaining)} other {scheme} row(s) stay "
                        f"({', '.join(remaining)}); "
                        if remaining
                        else f"no {scheme} rows left afterwards; "
                    )
                    + "no cleared_identifiers marker — the scheme stays "
                    "open for a later correct write; the pair is "
                    "suppressed in meta.dropped_identifiers so "
                    "enrichment can't re-add it; an "
                    "'identifier_dropped' ref_event logged."
                )
            )
        with self.store.tx() as conn:
            removed = self.store.drop_ref_identifier(ref.id, scheme, value, conn=conn)
            if removed is None:
                raise BadInput(
                    f"{handle}'s {scheme}={value!r} row was removed between "
                    "the check and the write — nothing was written",
                    next="re-list the ref's identifiers and retry if the "
                    "row is really still there",
                )
            self.store.append_event(
                ref.id,
                source="agent",
                event="identifier_dropped",
                payload={"reason": reason, "scheme": scheme, "value": removed},
                conn=conn,
            )
        return Response(
            body=(
                f"removed identifier {scheme}:{removed} from {handle} "
                + (
                    f"({len(remaining)} {scheme} row(s) kept); "
                    if remaining
                    else f"(no {scheme} rows left); "
                )
                + "ref_event 'identifier_dropped' logged; the pair is "
                "suppressed in meta.dropped_identifiers (an explicit "
                "re-add lifts it)."
            )
        )

    def _move_identifier_to(
        self, id: str | int, spec: Any, *, reason: str, dry: bool
    ) -> Response:
        """``edit(args={'move_identifier_to': {'scheme': …, 'value': …,
        'to': <ref>}})`` — re-home one ``ref_identifiers`` row onto
        another live ref (gr548255).

        The repair for a body op that carried a claim it shouldn't:
        ``split_body`` used to move *every* ``pdf_sha256`` row with the
        body, so a second file's row (a merge leftover, an alias for a
        different attachment) ended up claiming it for the minted ref
        while the donor — which still owns that file — lost it. One
        ``(scheme, value)`` row changes owner per call; the
        ``(id_kind, id_value)`` primary key means the value itself
        can't exist twice, so there is no merge to refuse — only the
        target's own state to check.

        Refusals: ``cite_key`` outright (a cite_key is the ref's
        handle — re-keying is ``args={'cite_key': …}``'s job); the
        source's own ``pdf_sha256`` *pointer* row (that is the
        attachment itself — ``move_pdf_to`` / ``move_body_to`` move it
        with the file); a scheme the source doesn't hold; a target
        that is not a live ref of this kind; and — for a
        *single-valued* scheme (``paper_id``/``pub_id``, the scalar
        reads in ``v_refs``) — a target already holding a different
        value. ``identifier_moved`` ref_events log on both refs with
        the reason.
        """
        from precis.ingest import paper_dump
        from precis.ingest.dedup import _SINGLE_ID_KINDS

        kind = self.spec.kind
        src, src_h = self._require_live_body_ref(id, "move_identifier_to")
        self._require_reason(
            reason,
            "move_identifier_to",
            kind,
            src_h,
            arg="{'scheme': '<scheme>', 'value': '<value>', 'to': 'pa<M>'}",
        )
        if not isinstance(spec, dict):
            raise BadInput(
                "move_identifier_to takes a dict — {'scheme': '<scheme>', "
                "'value': '<value>', 'to': '<target ref>'}",
                next=f"{render_verb('edit', kind, id=str(src_h), args={'move_identifier_to': {'scheme': 'pdf_sha256', 'value': '<sha>', 'to': 'pa<M>'}, 'reason': '<why>'})}",
            )
        scheme = str(spec.get("scheme") or "").strip().lower()
        value = _normalise_identifier(scheme, str(spec.get("value") or ""))
        to_raw = str(spec.get("to") or "").strip()
        if not scheme or not value or not to_raw:
            raise BadInput(
                "move_identifier_to needs 'scheme', 'value' and 'to' — "
                "one identifier row per call",
                next=f"{render_verb('edit', kind, id=str(src_h), args={'move_identifier_to': {'scheme': 'pdf_sha256', 'value': '<sha>', 'to': 'pa<M>'}, 'reason': '<why>'})}",
            )
        if scheme == "cite_key":
            raise BadInput(
                "move_identifier_to cannot move a cite_key — a cite_key "
                "is the ref's handle, not an external identifier",
                next=f"re-key instead: {render_verb('edit', kind, id=str(src_h), args={'cite_key': '<newkey>', 'reason': '<why>'})}",
            )
        tgt = self._resolve_ref_incl_retired(to_raw)
        if tgt is None:
            raise BadInput(
                f"move_identifier_to 'to'={to_raw!r} resolves to no {kind} ref",
                next=f"{render_verb('search', kind, q='...')} for the live "
                "target's pa<id> or slug",
            )
        tgt_h = _pa(tgt)
        if tgt.id == src.id:
            raise BadInput(
                "move_identifier_to 'to' names the record itself",
                next="pass the other live ref the identifier belongs to",
            )
        if tgt.retired_at is not None:
            chain_end = self.store.follow_supersede(tgt.id)
            if chain_end is not None:
                end_h = handle_registry.format_handle(tgt.kind, chain_end)
                raise BadInput(
                    f"{tgt_h} is itself merged into {end_h} — a move "
                    "must land on a live ref",
                    next=f"{render_verb('edit', kind, id=str(src_h), args={'move_identifier_to': {'scheme': str(scheme), 'value': str(value), 'to': str(end_h)}, 'reason': str(reason)})}",
                )
            raise BadInput(
                f"{tgt_h} is deleted (retired, no survivor) — a move "
                "must land on a live ref",
                next=f"{render_verb('search', kind, q='...')} for a live target",
            )
        pointer = (src.pdf_sha256 or "").strip().lower()
        if scheme == "pdf_sha256" and value == pointer:
            raise BadInput(
                f"pdf_sha256={value!r} is {src_h}'s pdf pointer — the "
                "identifier row moves with the file, not alone",
                next=f"move the attachment instead: {render_verb('edit', kind, id=str(src_h), args={'move_pdf_to': str(tgt_h), 'pdf_sha256': str(value), 'reason': str(reason)})}"
                f" (or 'move_body_to' "
                "when the body goes too); when the pointer sits on the "
                "wrong file, re-seat it at another pdf_sha256 the ref "
                f"already claims first: {render_verb('edit', kind, id=str(src_h), args={'pdf_pointer': '<sha>', 'reason': str(reason)})}"
                f", then retry this move",
            )
        with self.store.pool.connection() as conn:
            held = [
                str(r[0])
                for r in conn.execute(
                    "SELECT id_value FROM ref_identifiers "
                    "WHERE ref_id = %s AND id_kind = %s",
                    (src.id, scheme),
                ).fetchall()
            ]
            tgt_held = [
                str(r[0])
                for r in conn.execute(
                    "SELECT id_value FROM ref_identifiers "
                    "WHERE ref_id = %s AND id_kind = %s",
                    (tgt.id, scheme),
                ).fetchall()
            ]
            undo = paper_dump.undo_line(conn, src.id, src_h)
        if value not in {v.lower() for v in held}:
            raise BadInput(
                f"{src_h} has no {scheme}={value!r} identifier row",
                next=(
                    f"{src_h} holds {scheme}: {', '.join(held)} — pass "
                    "one of those as 'value'"
                    if held
                    else f"{render_verb('get', kind, id=str(src_h))} lists the "
                    "identifiers it does hold"
                ),
            )
        if scheme in _SINGLE_ID_KINDS and tgt_held:
            raise BadInput(
                f"{tgt_h} already holds {scheme}={tgt_held[0]!r} — "
                f"{scheme} is single-valued per ref, so the move would "
                "leave it claiming two",
                next=f"drop {tgt_h}'s row first if it is the wrong one: "
                f"{render_verb('edit', kind, id=str(tgt_h), args={'drop_identifier': {'scheme': str(scheme), 'value': str(tgt_held[0])}, 'reason': '<why>'})}"
                f", then retry",
            )
        if dry:
            rest = (
                f"{src_h} keeps {len(held) - 1} other {scheme} row(s)"
                if len(held) > 1
                else f"its last {scheme} row"
            )
            return Response(
                body=(
                    f"DRY RUN (no write) - would move identifier "
                    f"{scheme}:{value} from {src_h} to {tgt_h} ({rest}); "
                    f"'identifier_moved' ref_events logged on both.\n\n{undo}"
                )
            )
        with self.store.tx() as conn:
            # TOCTOU pin: lock both ref rows in ref_id order and
            # re-verify liveness + the row's ownership before moving it.
            locked = {
                int(r[0]): r
                for r in conn.execute(
                    "SELECT ref_id, retired_at, meta->>'superseded_by' "
                    "FROM refs WHERE ref_id = ANY(%s) "
                    "ORDER BY ref_id FOR NO KEY UPDATE",
                    ([src.id, tgt.id],),
                )
            }
            for ref_id, handle in ((src.id, src_h), (tgt.id, tgt_h)):
                row = locked.get(ref_id)
                if row is None or row[1] is not None or row[2] is not None:
                    raise BadInput(
                        f"{handle} was retired or merged since the "
                        "check — an identifier move needs both refs live",
                        next="re-resolve and retry the edit",
                    )
            if (
                scheme in _SINGLE_ID_KINDS
                and conn.execute(
                    "SELECT 1 FROM ref_identifiers WHERE ref_id = %s AND id_kind = %s",
                    (tgt.id, scheme),
                ).fetchone()
            ):
                raise BadInput(
                    f"{tgt_h} gained a {scheme} row since the check — "
                    f"{scheme} is single-valued per ref",
                    next="re-list the target's identifiers and retry",
                )
            moved = conn.execute(
                "UPDATE ref_identifiers SET ref_id = %s "
                "WHERE ref_id = %s AND id_kind = %s "
                "AND lower(id_value) = %s RETURNING id_value",
                (tgt.id, src.id, scheme, value),
            ).fetchone()
            if moved is None:
                raise BadInput(
                    f"{src_h}'s {scheme}={value!r} row was removed "
                    "between the check and the write — nothing moved",
                    next="re-list the ref's identifiers and retry if "
                    "the row is really still there",
                )
            payload = {
                "reason": reason,
                "scheme": scheme,
                "value": str(moved[0]),
                "from_ref_id": src.id,
                "to_ref_id": tgt.id,
            }
            self.store.append_event(
                src.id,
                source="agent",
                event="identifier_moved",
                payload=payload,
                conn=conn,
            )
            self.store.append_event(
                tgt.id,
                source="agent",
                event="identifier_moved",
                payload=payload,
                conn=conn,
            )
        remaining = [v for v in held if v.lower() != value]
        return Response(
            body=(
                f"moved identifier {scheme}:{moved[0]} from {src_h} to "
                f"{tgt_h} "
                + (
                    f"({len(remaining)} {scheme} row(s) stay on {src_h}); "
                    if remaining
                    else f"(no {scheme} rows left on {src_h}); "
                )
                + "ref_event 'identifier_moved' logged on both."
            )
        )

    def _declare_supplement(
        self, child_id: int, parent_handle: str, *, dry: bool = False
    ) -> Response:
        """Declare paper ``child_id`` the supplementary information of
        ``parent_handle`` (slug, ``pa<id>`` or numeric id) after the fact.

        Refuses (``BadInput``, with a ``next=`` hint) when the parent is not
        a live paper, is the child itself, is itself an SI record, or the
        child already has a supplement parent or holds a DOI of its own.
        One transaction: ``pdf_role='supplement'``, the part-of edge
        (:func:`precis.store.si_links.link_supplement`), ``meta.si_parent``,
        a ``Supporting Information: <parent title>`` retitle (unless it
        already has that prefix), the parent's year when the child has none,
        and a ``supplement_declared`` ref_event.
        """
        from precis.store.si_links import (
            SI_PDF_ROLE,
            link_supplement,
            supplement_parent,
            utc_stamp,
        )

        m = re.fullmatch(r"pa(\d+)", parent_handle, flags=re.IGNORECASE)
        try:
            _pslug, parent_id = self._resolve_paper_slug(
                int(m.group(1)) if m else parent_handle
            )
        except NotFound as exc:
            raise BadInput(
                f"supplement_of={parent_handle!r}: no such live paper",
                next='search {"t": "paper", "q": "..."} for the parent\'s slug or paN',
            ) from exc
        if parent_id == child_id:
            raise BadInput(
                "supplement_of= names the record itself",
                next="pass the PARENT paper's slug or paN",
            )
        refs = self.store.fetch_refs_by_ids(
            [child_id, parent_id], include_deleted=False
        )
        child, parent = refs.get(child_id), refs.get(parent_id)
        if child is None or parent is None:
            raise NotFound(
                f"{self.spec.kind} not found (child id={child_id} or "
                f"parent id={parent_id} no longer resolves)",
                next=(
                    f"{render_verb('get', self.spec.kind, id=child_id)} and "
                    f"{render_verb('get', self.spec.kind, id=parent_id)} to see "
                    "which is gone, then retry with the live pair"
                ),
            )
        child_h = child.slug or f"pa{child_id}"
        parent_h = parent.slug or f"pa{parent_id}"
        if parent.pdf_role == SI_PDF_ROLE:
            raise BadInput(
                f"{parent_h} is itself a supplement record; an SI cannot be the "
                "parent of another SI",
                next="pass the main paper this supplement belongs to",
            )
        with self.store.pool.connection() as conn:
            existing = supplement_parent(conn, child_id)
        if existing is not None:
            raise BadInput(
                f"{child_h} is already the supplement of "
                f"{existing[1] or 'pa' + str(existing[0])}",
                next="no change needed; to re-point it, unlink the existing "
                "part-of edge first",
            )
        if self.store.identifiers_for_refs([child_id]).get(child_id, {}).get("doi"):
            raise BadInput(
                f"{child_h} holds a DOI of its own; a supplement record carries "
                "none (it cites as its parent)",
                next=f"{render_verb('edit', 'paper', id=str(child_h), mode='replace', doi='')}"
                " to drop it first, then retry",
            )
        title = child.title or ""
        if not title.startswith("Supporting Information:"):
            title = f"Supporting Information: {parent.title or parent_h}"
        new_year = parent.year if child.year is None else None
        if dry:
            return Response(
                body=f"DRY RUN (no write) - would declare {child_h} the "
                f"supplementary information of {parent_h}; title {title!r}."
            )
        declared_at = utc_stamp()
        si_parent = {
            "ref_id": parent_id,
            "source": "manual",
            "declared_at": declared_at,
        }
        with self.store.tx() as conn:
            updated = self.store.update_paper_fields(
                child_id,
                title=title if title != child.title else None,
                year=new_year,
                meta_patch={"si_parent": si_parent},
                source="edit",
                conn=conn,
            )
            conn.execute(
                "UPDATE refs SET pdf_role = %s WHERE ref_id = %s",
                (SI_PDF_ROLE, child_id),
            )
            link_supplement(
                child_id, parent_id, store=self.store, conn=conn, set_by="agent"
            )
            self.store.append_event(
                child_id,
                source="edit",
                event="supplement_declared",
                payload={"parent_ref_id": parent_id, "parent": parent_h},
                conn=conn,
            )
            if title != child.title:
                meta = updated.meta or {}
                abstract_val = meta.get("abstract", "")
                kw = meta.get("keywords", [])
                rewrite_cards(
                    conn,
                    child_id,
                    title=updated.title or "",
                    author_names=_shared_author_names(updated.authors),
                    abstract=abstract_val if isinstance(abstract_val, str) else "",
                    keywords=list(kw) if isinstance(kw, list) else [],
                )
        return Response(
            body=f"declared {child_h} the supplementary information of "
            f"{parent_h}; cite as {parent_h}."
        )

    def _article_identity_warnings(
        self, ref_id: int, *, title: str | None, doi: str | None
    ) -> list[str]:
        """Advisory evidence checks from the article opening, never chunk zero.

        Issue-page PDFs can start with another article's tail (gr663170).
        Keep legitimate repairs writable: lexical absence is a warning,
        not proof that the proposed identity is wrong.
        """
        from precis.ingest.article_spread import article_start_ord, foreign_tail_ord
        from precis.utils.title_body import title_body_score

        warnings: list[str] = []
        if any(
            tag.namespace == "open" and tag.value == "multi-article"
            for tag in self.store.tags_for(ref_id)
        ):
            warnings.append(
                "warning: tagged multi-article: no single title exists - split it "
                "(see precis-paper-ref-help) instead of retitling"
            )
        chunks = self.store.chunks.list_chunks_for_ref(ref_id)
        start = article_start_ord(self.store, ref_id) or foreign_tail_ord(chunks) or 0
        article = [chunk for chunk in chunks if chunk.ord >= start]
        if title is not None and article:
            score = title_body_score(title, "\n".join(c.text for c in article[:6]))
            if score is not None and score.score < 0.5:
                warnings.append(
                    "warning: title not supported by the article body "
                    f"(score {score.score:.2f}; missing: {', '.join(score.missing)}) "
                    "- check the title block, not chunk 0 "
                    f"(matched: {', '.join(score.matched) or 'none'})"
                )
        if doi is not None and len(chunks) >= 3:
            if not any(doi.casefold() in c.text.casefold() for c in article):
                warnings.append(
                    "warning: doi not found in the body outside the leading chunks"
                )
        return warnings

    def _doi_edit_warning(self, ref_id: int, *, doi: str, current_title: str) -> str:
        """Warn when a DOI edit risks a future wrong-paper metadata clobber.

        gr180189: an agent edited a paper's DOI to the wrong record, and
        the next metadata re-resolve pass (which trusts any DOI on file)
        overwrote the real title/authors with the other paper's — the
        stub had no ``authors_resolved_at`` stamp yet, so nothing gated
        it. This never blocks the edit (a corrected DOI is exactly what
        the edit affordance is for) — it just makes the risk visible.

        Called **after** the caller's edit transaction has committed —
        it does a synchronous Crossref HTTP round-trip
        (:func:`precis.ingest.crossref.lookup_crossref`), and a slow or
        hung Crossref call must never hold the row lock / pooled
        connection open on ``refs`` (and risk tripping an
        idle-in-transaction timeout that rolls back the legitimate DOI
        edit). Its own ``ref_events`` write below runs on a fresh
        one-shot connection for the same reason.

        Always records a ``doi_edit_metadata_risk`` ref_event noting the
        DOI change happened on a paper that already carries an extracted
        title, so a later re-resolve may replace it. When Crossref is
        reachable, also does a **best-effort**, no-write lookup of the
        new DOI (reusing :func:`precis.ingest.crossref.lookup_crossref`
        — the same lookup :meth:`_render_health` already performs, no
        new dependency) and compares its title against *current_title*
        via :func:`precis.ingest._text_norm.best_jaccard`; a score below
        :data:`_DOI_EDIT_TITLE_MISMATCH_THRESHOLD` sharpens the warning
        into the actual gr180189 signature ("this DOI looks like a
        different paper"). A lookup failure/timeout/miss silently falls
        back to the generic note — never raises.
        """
        warning = (
            f"note: doi changed to {doi!r} on a paper that already has a "
            "title — a future metadata re-resolve may overwrite title/"
            "authors from the new DOI's record"
        )
        event_payload: dict[str, Any] = {"doi": doi, "title": current_title}
        try:
            from precis.ingest._text_norm import best_jaccard
            from precis.ingest.crossref import lookup_crossref

            mailto = settings.get_str("contact.crossref_mailto") or ""
            resolved = lookup_crossref(doi, mailto=mailto)
            resolved_title = (resolved or {}).get("title")
            if resolved_title and str(resolved_title).strip():
                score, _, _ = best_jaccard(current_title, str(resolved_title))
                event_payload["crossref_title"] = resolved_title
                event_payload["title_score"] = round(score, 3)
                if score < _DOI_EDIT_TITLE_MISMATCH_THRESHOLD:
                    warning = (
                        f"WARNING: doi {doi!r} resolves on Crossref to "
                        f"{resolved_title!r}, which looks different from "
                        f"the stored title {current_title!r} (similarity "
                        f"{score:.2f}) — this DOI may belong to a "
                        "different paper; verify before keeping this edit"
                    )
        except Exception:
            pass
        try:
            # No conn= — the edit tx has already committed by the time
            # this runs, so this writes on its own short-lived pooled
            # connection rather than piggybacking on a (closed) tx.
            self.store.append_event(
                ref_id,
                source="edit",
                event="doi_edit_metadata_risk",
                payload=event_payload,
            )
        except Exception:
            pass
        return warning

    def _render_paper_dry_run(
        self,
        ref_id: int,
        *,
        new_title: str | None,
        year: int | None,
        new_authors: list[dict[str, Any]] | None,
        meta_patch: dict[str, Any],
        doi: str | None,
        arxiv: str | None,
        new_editors: list[dict[str, Any]] | None = None,
        doi_clear: bool = False,
        arxiv_clear: bool = False,
    ) -> Response:
        """Preview a bibliographic metadata patch without writing it.

        Mirrors the file-kind dry_run contract (real preview, no I/O)
        adapted to a field patch rather than a text buffer: reads the
        live ``Ref`` + identifiers, renders each changed field as
        ``old → new``, and touches neither ``refs`` nor
        ``ref_identifiers`` — no :meth:`Store.tx` is opened.

        gr341499: a ``doi=`` / ``arxiv=`` edit can fail atomically at
        commit time — the real write (:meth:`Store.set_ref_identifier`)
        raises :class:`BadInput` when the value is already claimed by a
        *different* **live** ref (the ``(id_kind, id_value)`` uniqueness
        that ``ref_identifiers`` enforces; migration 0049's
        BEFORE-UPDATE trigger lowercases stored DOIs, so the collision
        is case-insensitive) — but that check never ran here, so
        ``dry_run='full'`` reported success on a commit that would
        actually fail. Mirrors it with :meth:`Store.find_ref_by_identifier`
        (the same ``(id_kind, id_value) ... AND retired_at IS NULL``
        lookup the real write's own conflict check runs) for both
        fields, and raises the identical error dry-run would hit for
        real rather than silently implying the write will succeed.
        Every other field this method previews (title / year / authors
        / abstract / journal / entry_type) has no commit-time
        validation beyond "the ref is still live", which the
        ``NotFound`` above already covers — there's nothing else to
        skip.
        """
        old = self.store.fetch_refs_by_ids([ref_id], include_deleted=False).get(ref_id)
        if old is None:
            raise NotFound(
                f"{self.spec.kind} id={ref_id} not found",
                next=(
                    f"{render_verb('search', self.spec.kind, q='<title words>')} for the "
                    "current slug, then retry with it"
                ),
            )
        old_ids = self.store.identifiers_for_refs([ref_id]).get(ref_id, {})
        for scheme, value in (("doi", doi), ("arxiv", arxiv)):
            if not value or not str(value).strip():
                continue
            owner_id = self.store.find_ref_by_identifier(scheme, str(value))
            if owner_id is not None and owner_id != ref_id:
                # gr634191: same merge_into pointer the real write's
                # set_ref_identifier collision names — the session MCP
                # can fold the pair, no web-UI detour.
                owner = self.store.fetch_refs_by_ids(
                    [owner_id], include_deleted=True
                ).get(owner_id)
                owner_h = (
                    _pa(owner)
                    if owner is not None
                    else handle_registry.format_handle(self.spec.kind, owner_id)
                )
                this_h = handle_registry.format_handle(self.spec.kind, ref_id)
                raise BadInput(
                    f"{scheme}={str(value).strip()!r} already belongs to ref id={owner_id}",
                    next=(
                        f"preview the merge: {render_verb('edit', self.spec.kind, id=str(this_h), args={'merge_into': str(owner_h), 'reason': '<why>'}, dry_run=True)}"
                        " — the ref with chunks/body and "
                        "inbound citations should be the survivor; "
                        f"flip the pair if that is {this_h}"
                    ),
                )
        lines: list[str] = []
        if new_title is not None:
            lines.append(f"title: {old.title!r} → {new_title!r}")
        if year is not None:
            lines.append(f"year: {old.year!r} → {year!r}")
        if new_authors:
            old_n = len(old.authors or [])
            lines.append(f"authors: {old_n} → {len(new_authors)}")
        if "abstract" in meta_patch:
            old_abstract = (old.meta or {}).get("abstract", "")
            new_abstract = meta_patch["abstract"]
            old_len = len(old_abstract) if isinstance(old_abstract, str) else 0
            lines.append(f"abstract: {old_len} chars → {len(new_abstract)} chars")
        if "journal" in meta_patch:
            old_journal = (old.meta or {}).get("journal") or "(none)"
            lines.append(f"journal: {old_journal!r} → {meta_patch['journal']!r}")
        if "entry_type" in meta_patch:
            old_entry_type = (old.meta or {}).get("entry_type") or "(none)"
            lines.append(
                f"entry_type: {old_entry_type!r} → {meta_patch['entry_type']!r}"
            )
        for meta_key in ("volume", "number", "pages", "url"):
            if meta_key in meta_patch:
                old_val = (old.meta or {}).get(meta_key) or "(none)"
                lines.append(f"{meta_key}: {old_val!r} → {meta_patch[meta_key]!r}")
        for meta_key, label in (
            ("container_title", "booktitle"),
            ("publisher", "publisher"),
        ):
            if meta_key in meta_patch:
                old_val = (old.meta or {}).get(meta_key) or "(none)"
                lines.append(f"{label}: {old_val!r} → {meta_patch[meta_key]!r}")
        if new_editors:
            old_n = len((old.meta or {}).get("editors") or [])
            lines.append(f"editors: {old_n} → {len(new_editors)}")
        if doi:
            lines.append(f"doi: {old_ids.get('doi', '(none)')!r} → {doi!r}")
        elif doi_clear:
            lines.append(f"doi: {old_ids.get('doi', '(none)')!r} → (cleared)")
        if arxiv:
            lines.append(f"arxiv: {old_ids.get('arxiv', '(none)')!r} → {arxiv!r}")
        elif arxiv_clear:
            lines.append(f"arxiv: {old_ids.get('arxiv', '(none)')!r} → (cleared)")
        body = "\n".join(f"  {line}" for line in lines) if lines else "  (no change)"
        return Response(
            body=(
                f"DRY RUN (no write) — would update {self.spec.kind} id={ref_id}:\n"
                f"{body}"
            )
        )

    def tag(  # type: ignore[override]
        self,
        *,
        id: str | int | list[str | int],
        add: list[str] | None = None,
        remove: list[str] | None = None,
        reason: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Apply the same tag edits to one or more papers atomically.

        ``id`` accepts a single paper address or a nonempty list with no size
        cap. Resolve every address before writing so a missing paper aborts
        the whole call. Collapse aliases by ref id so each paper gets one
        edit and one optional ``agent/retagged`` audit event. The edits and
        events share one transaction.
        """
        require_tag_ops("paper", add, remove)
        # ``apply_tag_ops`` below parses with kind="paper" (cfp
        # shares this door) — the guard resolves the same way.
        _refuse_system_dream(add, kind="paper", verb="tag")
        ids = id if isinstance(id, list) else [id]
        if not ids:
            raise BadInput(
                "id=[] is empty — pass at least one paper",
                next="pass a paper slug, a pa handle, or a list of paper ids",
            )
        papers: dict[int, str] = {}
        for ident in ids:
            slug, ref_id = self._resolve_paper_slug(ident)
            papers.setdefault(ref_id, slug)

        receipts: list[str] = []
        audit_reason = (reason or "").strip()
        with self.store.tx() as conn:
            for ref_id, slug in papers.items():
                n_added, n_removed = apply_tag_ops(
                    self.store, "paper", ref_id, tags=add, untags=remove, conn=conn
                )
                if audit_reason:
                    self.store.append_event(
                        ref_id,
                        source="agent",
                        event="retagged",
                        payload={"reason": audit_reason},
                        conn=conn,
                    )
                receipts.append(
                    format_link_tag_ack(
                        kind=self.spec.kind,
                        ref_label=slug,
                        n_links_added=0,
                        n_links_removed=0,
                        n_tags_added=n_added,
                        n_tags_removed=n_removed,
                    )
                )
        if isinstance(id, list):
            receipts.insert(
                0, f"tagged {len(papers)} {self.spec.kind} refs in one transaction"
            )
        return Response(body="\n".join(receipts))

    def link(  # type: ignore[override]
        self,
        *,
        id: str | int,
        target: str | None = None,
        mode: str = "add",
        rel: str | None = None,
        meta: dict[str, Any] | None = None,
        reason: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Add or remove a link from this paper to another ref.

        ``meta`` (edge metadata, add-only) lands on the link row —
        a machine writer's admission annotation (``meta.evidence``
        chunk pins, ``meta.{model,prompt_version,run_id,why}``) reaches
        the gate at ``store.add_link`` through it (gr504789).
        ``reason=`` is the kwarg spelling of ``meta={'reason': …}``
        (:func:`merge_link_reason`, gr626896).
        """
        target = require_link_target("paper", target)
        validate_link_mode(mode)
        meta = merge_link_reason(meta, reason, mode=mode)
        slug, ref_id = self._resolve_paper_slug(id)
        n_added, n_removed, proposals = apply_link_ops(
            self.store,
            ref_id,
            link=target if mode == "add" else None,
            unlink=target if mode == "remove" else None,
            rel=rel,
            meta=meta,
            merge_meta=meta is not None,
            hub=getattr(self, "hub", None),
        )
        return Response(
            body=format_link_tag_ack(
                kind=self.spec.kind,
                ref_label=slug,
                n_links_added=n_added,
                n_links_removed=n_removed,
                n_tags_added=0,
                n_tags_removed=0,
                proposals=proposals,
            )
        )

    # -- rendering helpers ---------------------------------------------------

    def _si_overview_lines(self, ref: Ref) -> list[str]:
        """One line naming the parent on an SI ref, or listing the SI refs on
        a parent (empty for a paper with neither)."""
        from precis.store.si_links import supplement_children, supplement_parent

        if ref.pdf_role == "supplement":
            with self.store.pool.connection() as conn:
                parent = supplement_parent(conn, ref.id)
            if parent is None:
                return []
            p = parent[1] or str(parent[0])
            return [f"supplementary information of {p} — cite as {p}"]
        # Parent side: list every live SI ref unconditionally — a
        # hand-declared supplement (``edit(supplement_of=…)`` or an inbox
        # sidecar drop) leaves no ``si_*`` stamp on the parent, so gating
        # on ``si_fetch``/``si_fetched`` hid exactly those links (gr613071).
        # One indexed lookup per overview.
        meta = ref.meta or {}
        with self.store.pool.connection() as conn:
            kids = supplement_children(conn, ref.id)
        shown = ", ".join(k[1] or str(k[0]) for k in kids)
        lines = [f"supplementary information: {shown}"] if kids else []
        for item in meta.get("si_skipped") or []:
            if isinstance(item, dict) and item.get("url"):
                lines.append(
                    f"supplement exists, not ingested ({item.get('reason') or 'non_pdf'}): "
                    f"{item['url']}"
                )
        return lines

    def _overview_meta_lines(self, ref: Ref) -> list[str]:
        """Extra overview metadata supplied by typed paper subclasses."""
        return []

    def _render_overview(self, ref: Ref) -> Response:
        meta = ref.meta or {}
        doi = meta.get("doi")
        year = meta.get("year")
        authors_raw = meta.get("authors")
        authors = _format_authors(authors_raw)
        journal = _clean_inline_text(str(meta.get("journal") or ""))
        n_blocks = self.store.chunks.count_chunks(ref.id)

        lines: list[str] = []
        banner = _paper_banner(ref, store=self.store)
        if banner:
            lines.append(banner)
            lines.append("")
        lines.extend([f"# {_pa(ref)}", f"_{title_md(ref.title)}_"])
        if authors:
            lines.append(authors)
        venue: list[str] = []
        if journal:
            venue.append(journal)
        if year:
            venue.append(str(year))
        if venue:
            lines.append(", ".join(venue))
        # Venue metrics (gr606422): SJR quartile + OpenAlex source stats
        # joined on meta.issn — quiet when the feed never covered the
        # venue or none was loaded.
        issn = str(meta.get("issn") or "").strip()
        if issn:
            paper_year = None
            with contextlib.suppress(TypeError, ValueError):
                paper_year = int(str(year).strip()) if year is not None else None
            vm = self.store.venue_metrics_for_issn(issn, year=paper_year)
            if vm is not None:
                lines.append(_venue_metrics_line(vm))
        if doi:
            lines.append(f"doi: {doi}")
        # Whole-record cite marker (gr514384): a typed software/dataset
        # record shows its genre + version, and — while it still carries
        # no passages (the live predicate) — the cite-whole recipe the
        # author needs. A typed record that since gained a body loses
        # the cite-whole half and reads like an ordinary paper again.
        rt = record_type_of(meta)
        if rt:
            ver = str(meta.get("version") or "").strip()
            line = f"{rt} record" + (f" v{ver}" if ver else "")
            if is_record_cite(self.store, ref):
                line += f" — cite whole: [{_pa(ref)}]; no passages"
            lines.append(line)
        lines.extend(self._si_overview_lines(ref))
        lines.extend(self._overview_meta_lines(ref))
        # gr515633: the categorizer hint line — enabled ref-level axes +
        # topic: tags, "(not yet classified)" per missing axis. Machine
        # output, marked as a filter hint, not curated truth.
        from precis.categorizers import ref_hint_line

        hint = ref_hint_line(self.store, ref)
        if hint:
            lines.append(hint)
        lines.append("")
        lines.append(f"{n_blocks} block{'s' if n_blocks != 1 else ''}")
        abstract = meta.get("abstract")
        if abstract:
            lines.append("")
            # Strip JATS XML *before* excerpting — otherwise the
            # 500-char window can chop a tag mid-attribute and the
            # downstream "<jats:" sniff won't catch the dangling
            # garbage. The MCP critic flagged the default overview
            # leaking ``<jats:title>Abstract</jats:title><jats:p>…``
            # verbatim into the response body; ``_strip_jats`` is
            # the same helper view='abstract' uses, so the two
            # paths agree on cleanup.
            lines.append(_excerpt(_strip_jats(str(abstract)), limit=500))
        else:
            # gr520232: a Marker-ingested paper often has the abstract
            # only as leading body text — show it, labelled so it never
            # reads as the publisher's meta.
            generated = self._generated_abstract(ref)
            preview = (
                None
                if generated
                else self.store.chunks.abstract_previews([ref.id]).get(ref.id)
            )
            if generated:
                lines.append("")
                lines.append(f"_no abstract on file — {GENERATED_LABEL}:_")
                lines.append(_excerpt(generated, limit=500))
            elif preview:
                lines.append("")
                lines.append("_no abstract on file — leading body text:_")
                lines.append(_excerpt(str(preview), limit=500))

        body = "\n".join(lines)
        next_steps = [
            (
                f"{render_verb('get', None, id=str(_pa(ref)), view='toc')}",
                "see the TOC",
            ),
        ]
        first_blocks = _first_blocks_step(ref, n_blocks)
        if first_blocks is not None:
            next_steps.append(first_blocks)
        # BibTeX only makes sense for citable evidence; a spec-role doc
        # (a call-for-proposal) is never cited, so skip the hint.
        if self.spec.corpus_role == "evidence":
            next_steps.append(
                (
                    f"{render_verb('get', None, id=str(_pa(ref)), view='bibtex')}",
                    "get the BibTeX entry",
                )
            )
        next_steps.append(
            (
                f"{render_verb('search', ref.kind, q='...', scope=str(_pa(ref)))}",
                f"search blocks within this {ref.kind}",
            )
        )
        body += render_next_section(next_steps)
        # Change B: surface the ref-to-ref link graph on the default
        # read too — not just ``view='links'`` — so an agent reading a
        # paper the plain way still sees its evidential edges (cites,
        # supports, contradicts, …). Capped + priority-sorted so a
        # heavily-linked paper doesn't blow the response budget; the
        # overflow line points at ``view='links'`` for the rest.
        # gr311679: shares ``DEFAULT_LINK_ROW_CAP`` with the numeric-ref
        # bare-``get`` callsite instead of a duplicated ``limit=12``
        # literal.
        from precis.handlers._links_render import (
            DEFAULT_LINK_ROW_CAP,
            render_links_section,
        )

        body += render_links_section(
            self.store, ref, limit=DEFAULT_LINK_ROW_CAP, priority=True
        )
        # Append-only note timeline (gr521094): the overview shows the
        # newest note in full + older one-liners; view='comments' is the
        # complete read.
        notes = tl.render_comments(
            ref,
            self._note_chunks(ref.id),
            kind=self.spec.kind,
            number_of=_note_number,
        )
        if notes:
            body += "\n\n" + notes
        return Response(
            body=body,
            result_budget_hint=(
                f"{render_verb('get', None, id=str(_pa(ref)), view='toc')} maps this {ref.kind}"
                + (
                    f"; {render_verb('get', None, id=_pa(ref) + '~<a>..<b>')} reads a range"
                    if n_blocks
                    else ""
                )
            ),
        )

    def _render_ops_view(
        self, ref: Ref, args: dict[str, Any] | None = None
    ) -> Response:
        """``view='ops'`` — the ref's whole stored state as a
        ``precis-paper-dump/1`` fenced block (gr517423 slice 1:
        :mod:`precis.ingest.paper_dump`), paged over every chunk by
        ``args={'page': N, 'page_size': K}`` exactly like the se kind's
        ops export. This is the undo the ``drop_body``/``clear_abstract``
        /``split_body``/``move_body_to`` dry runs point at; the restore
        door that consumes it is slice 2 of the same spec."""
        from precis.ingest import paper_dump

        handle = _pa(ref)
        with self.store.pool.connection() as conn:
            body = paper_dump.render_ops(
                conn,
                ref_id=ref.id,
                title=ref.title or handle,
                handle=handle,
                args=dict(args) if args is not None else None,
            )
        return Response(
            body=body,
            # Same fold-recovery hint as the se export: a folded dump's
            # middle is only reachable by slicing.
            result_budget_hint=(
                f"{render_verb('get', 'paper', id=handle, view='ops', page='<n>', page_size='<count>')}"
                " fetches one "
                "slice of the dump — the concatenated slices' `chunks` "
                "arrays are the whole export"
            ),
        )

    def _render_pdf_link_view(
        self, ref: Ref, args: dict[str, Any] | None = None
    ) -> Response:
        """``view='pdf_link'`` — a signed, short-lived download URL for
        the ref's held PDF (gr517423 slice 3: :mod:`precis.file_links`).
        Bytes never ride an MCP result; precis_web streams them to the
        token bearer at ``GET /files/pdf/<sha>?t=<token>``. Reusable
        until expiry — ``args={'ttl_s': …}``, default 600, cap 3600.
        """
        from precis.handlers._doc_pdf import render_pdf_link

        return render_pdf_link(self.store, ref, args)

    def _render_page_image_view(
        self, ref: Ref, args: dict[str, Any] | None = None
    ) -> Response:
        """``view='page_image'`` — a figure's pixels (gr520326): a
        stored figure crop when the named chunk carries one, else one
        page of the ref's held PDF rendered to PNG.

        The image travels in the result (``Response.images``, an
        ``ImageContent`` block on the MCP wire) — a client with no way
        to fetch a URL still sees the page (gr719555). The signed link
        stays beside it for humans and for the cases the image cannot
        ride (:func:`_inline_image`): precis_web streams
        ``GET /files/blob/<sha>`` for a ``chunk_blobs`` crop,
        ``GET /files/pdf_page/<sha>/<page>`` for a page render (fitz) —
        the ``file_links`` contract of ``pdf_link``.
        ``args={'page': N}`` is the 0-based PDF page
        — the numbering ``chunks.page_first`` and Marker ``page-N``
        spans share. ``args={'ord': N}`` names a body chunk: a stored
        crop wins, else the chunk's page resolves server-side (own
        ``page-N`` span → nearest neighbour span → ``page_first``).
        ``ttl_s`` rides like ``pdf_link``'s.
        """
        from precis import file_links
        from precis import secrets as vault

        handle = _pa(ref)
        a = args or {}
        page_raw: Any = a.get("page")
        ord_raw: Any = a.get("ord")
        if (page_raw is None) == (ord_raw is None):
            raise BadInput(
                'page_image wants exactly one of "page": "<N>" '
                '(0-based PDF page) or "ord": "<N>" (a body chunk)',
                next=(
                    f"{render_verb('get', None, id=str(handle), view='page_image', ord='<ord from a caption/figure chunk>')}"
                ),
            )
        ttl_raw = a.get("ttl_s", file_links.DEFAULT_TTL_S)
        try:
            ttl_s = int(ttl_raw)
        except (TypeError, ValueError, OverflowError):
            raise BadInput(
                f"args['ttl_s'] must be seconds, got {ttl_raw!r}",
                next=f"{render_verb('get', None, id=str(handle), view='page_image')}",
            ) from None
        ttl_s = max(1, min(ttl_s, file_links.MAX_TTL_S))

        base = (
            vault.get_secret(file_links.WEB_BASE_URL_SECRET, store=self.store) or ""
        ).rstrip("/")

        def _mint_url(sha: str, path: str) -> tuple[str, str]:
            token = file_links.mint("get", sha, ref.id, ttl_s, store=self.store)
            exp = file_links.parse(token).exp
            expires = datetime.fromtimestamp(exp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            return f"{base}{path}?t={token}", expires

        stem = ref.slug or handle
        banner = (
            []
            if base
            else [
                "PRECIS_WEB_BASE_URL is not set — the link below is "
                "path-only; prepend the precis_web origin to fetch it "
                "(the operator sets it with `precis secret set "
                "PRECIS_WEB_BASE_URL` or on /secrets)."
            ]
        )

        blob_sha: str | None = None
        blob_ord: int | None = None
        if ord_raw is not None:
            try:
                ord_i = int(ord_raw)
            except (TypeError, ValueError, OverflowError):
                raise BadInput(
                    f"args['ord'] must be a chunk ord, got {ord_raw!r}",
                    next=f"{render_verb('get', None, id=str(handle), view='page_image', page=0)}",
                ) from None
            chunk = self.store.chunks.get_chunk(ref.id, pos=ord_i)
            if chunk is None:
                raise NotFound(
                    f"no body chunk at ~{ord_i} in {handle}",
                    next=f"{render_verb('get', None, id=str(handle), view='toc')}",
                )
            hit = self.store.chunks.image_blobs_for_ords(ref.id, [ord_i]).get(ord_i)
            if hit is not None:
                _cid, blob_sha, _mime = hit
                blob_ord = ord_i
            else:
                page, _exact = self._chunk_page_hint(ref.id, chunk)
                if page is None:
                    raise NotFound(
                        f"~{ord_i} in {handle} has no stored figure image "
                        "and no page can be derived for it",
                        next=f"{render_verb('get', None, id=str(handle), view='pdf_link')}",
                    )
                page_raw = page

        if blob_sha is not None:
            url, expires = _mint_url(blob_sha, f"/files/blob/{blob_sha}")
            blob = self.store.chunks.chunk_blob_for_ref(blob_sha, ref.id)
            images, image_line = _inline_image(
                blob[0] if blob else None,
                blob[1] if blob else "",
                "the stored crop is gone",
            )
            lines = [
                *banner,
                f"# {handle} — figure image link (chunk ~{blob_ord})",
                f"url: {url}",
                f"expires: {expires} (reusable until then)",
                f"sha256: {blob_sha}",
                image_line,
                "",
                f"curl -fo {shlex.quote(stem + f'-c{blob_ord}.img')} '{url}'",
            ]
            return Response(body="\n".join(lines), images=images)

        try:
            page = int(page_raw)
        except (TypeError, ValueError, OverflowError):
            raise BadInput(
                f"args['page'] must be a 0-based PDF page, got {page_raw!r}",
                next=f"{render_verb('get', None, id=str(handle), view='page_image', page=0)}",
            ) from None
        if page < 0:
            raise BadInput(
                f"args['page'] must be >= 0, got {page}",
                next=f"{render_verb('get', None, id=str(handle), view='page_image', page=0)}",
            )
        sha = getattr(ref, "pdf_sha256", None)
        if not sha:
            raise BadInput(
                f"{handle} holds no PDF — no page to render",
                next=(
                    f"{render_verb('put', ref.kind, id=str(handle), pdf_url='https://…/x.pdf')}"
                ),
            )
        with self.store.pool.connection() as conn:
            row = conn.execute(
                "SELECT page_count FROM pdfs WHERE pdf_sha256 = %s", (sha,)
            ).fetchone()
        if row and row[0] is not None and page >= int(row[0]):
            raise BadInput(
                f"page {page} is past the end — {handle}'s PDF has {int(row[0])} pages",
                next=f"{render_verb('get', None, id=str(handle), view='page_image', page=(int(row[0]) - 1))}",
            )
        png, missing = self._local_page_png(ref, sha, page)
        images, image_line = _inline_image(png, "image/png", missing)
        url, expires = _mint_url(sha, f"/files/pdf_page/{sha}/{page}")
        lines = [
            *banner,
            f"# {handle} — page {page} image link",
            f"url: {url}",
            f"expires: {expires} (reusable until then)",
            f"page: {page} (0-based PDF index)",
            image_line,
            "",
            f"curl -fo {shlex.quote(stem + f'-p{page}.png')} '{url}'",
        ]
        return Response(body="\n".join(lines), images=images)

    def _render_read_region_view(
        self, ref: Ref, args: dict[str, Any] | None = None
    ) -> Response:
        """``view='read_region'`` — a checked reading of one page region
        (gr719555): the crop goes to a server-side vision model and the
        transcribed text comes back with its provenance, so a client with
        no way to look at pixels can still verify a glyph-damaged table.

        ``args={'page': N}`` (0-based) or ``{'ord': N}`` names the page;
        ``args={'bbox': [x0, y0, x1, y1]}`` is the region as page
        fractions 0-1 from the top-left (default: the whole page);
        ``args={'question': '…'}`` focuses the reading. The reply names
        the extractor — engine, model, version, settings — so the same
        region can be re-read later and the readings compared. The crop
        rides in the result as an image block for multimodal clients.
        """
        from precis.figdigit import render_page_png  # noqa: F401  (dep probe)
        from precis.utils.llm.router import LlmImage, LlmRequest, Tier, route

        handle = _pa(ref)
        a = args or {}
        nxt = f"{render_verb('get', None, id=str(handle), view='read_region', page=0)}"
        page_raw: Any = a.get("page")
        ord_raw: Any = a.get("ord")
        if (page_raw is None) == (ord_raw is None):
            raise BadInput(
                'read_region wants exactly one of "page": "<N>" '
                '(0-based PDF page) or "ord": "<N>" (a body chunk)',
                next=nxt,
            )
        if ord_raw is not None:
            try:
                ord_i = int(ord_raw)
            except (TypeError, ValueError, OverflowError):
                raise BadInput(
                    f"args['ord'] must be a chunk ord, got {ord_raw!r}", next=nxt
                ) from None
            chunk = self.store.chunks.get_chunk(ref.id, pos=ord_i)
            if chunk is None:
                raise NotFound(
                    f"no body chunk at ~{ord_i} in {handle}",
                    next=f"{render_verb('get', None, id=str(handle), view='toc')}",
                )
            page_raw, _exact = self._chunk_page_hint(ref.id, chunk)
            if page_raw is None:
                raise NotFound(
                    f"no page can be derived for ~{ord_i} in {handle}", next=nxt
                )
        try:
            page = int(page_raw)
        except (TypeError, ValueError, OverflowError):
            raise BadInput(
                f"args['page'] must be a 0-based PDF page, got {page_raw!r}",
                next=nxt,
            ) from None
        if page < 0:
            raise BadInput(f"args['page'] must be >= 0, got {page}", next=nxt)
        bbox_raw = a.get("bbox")
        clip: tuple[float, float, float, float] | None = None
        if bbox_raw is not None:
            try:
                x0, y0, x1, y1 = (float(v) for v in bbox_raw)
            except (TypeError, ValueError, OverflowError):
                raise BadInput(
                    f"args['bbox'] must be [x0, y0, x1, y1], got {bbox_raw!r}",
                    next=nxt,
                ) from None
            if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
                raise BadInput(
                    "args['bbox'] is page fractions 0-1 with x0<x1 and y0<y1 "
                    f"(origin top-left), got {bbox_raw!r}",
                    next=nxt,
                )
            clip = (x0, y0, x1, y1)
        question = str(a.get("question") or "").strip()
        sha = getattr(ref, "pdf_sha256", None)
        if not sha:
            raise BadInput(
                f"{handle} holds no PDF — no page to read",
                next=(
                    f"{render_verb('put', ref.kind, id=str(handle), pdf_url='https://…/x.pdf')}"
                ),
            )
        dpi = _READ_REGION_DPI
        png, missing = self._local_page_png(ref, sha, page, clip=clip, dpi=dpi)
        if png is None:
            raise BadInput(
                f"cannot read the region: {missing}",
                next=f"{render_verb('get', None, id=str(handle), view='page_image', page=page)}",
            )
        prompt = _READ_REGION_PROMPT + (
            f"\nQuestion to answer from the image: {question}\n" if question else ""
        )
        res = route(
            LlmRequest(
                tier=Tier.BIG,
                source="paper:read_region",
                prompt=prompt,
                images=(LlmImage(data=png),),
                max_usd=_READ_REGION_MAX_USD,
                timeout_s=120.0,
            )
        )
        if res.error or not (res.text or "").strip():
            raise BadInput(
                f"the reading model gave no answer ({res.error or 'empty reply'})",
                next=f"{render_verb('get', None, id=str(handle), view='page_image', page=page)}",
            )
        images, image_line = _inline_image(png, "image/png", "")
        region = "whole page" if clip is None else f"bbox {list(clip)}"
        lines = [
            f"# {handle} — reading of page {page} ({region})",
            "",
            res.text.strip(),
            "",
            "## provenance",
            f"extractor: {_READ_REGION_EXTRACTOR} v{_READ_REGION_VERSION}",
            f"model: {res.model or 'unknown'} (tier {res.tier or Tier.BIG.value})",
            f"settings: dpi={dpi:g}, region={region}, "
            f"question={question!r}, max_usd={_READ_REGION_MAX_USD}",
            "status: unchecked machine reading — verify before it becomes a correction",
            image_line,
        ]
        return Response(body="\n".join(lines), images=images)

    def _local_page_png(
        self,
        ref: Ref,
        sha: str,
        page: int,
        clip: tuple[float, float, float, float] | None = None,
        dpi: float = 200.0,
    ) -> tuple[bytes | None, str]:
        """``(PNG, '')`` for one page of the ref's held PDF rendered on
        this node, or ``(None, why)`` when it cannot be — the caller then
        answers with the link alone.

        The same resolve and render as the ``/files/pdf_page`` route, so
        the inline image and the linked one are the same pixels: recorded
        ``storage_path`` (as-is, then rebased), else the cite_key
        convention, and a convention hit serves only when its size
        matches the ``pdfs`` record (a replace can leave older bytes
        under the same name). A page the file does not have refuses.
        """
        from pathlib import Path

        from precis.corpus_layout import (
            corpus_roots_from_env,
            rebase_onto_local,
            resolve_local_pdf,
        )
        from precis.figdigit import render_page_png

        roots = corpus_roots_from_env()
        recorded = self.store.pdf_storage_path(sha)
        path = resolve_local_pdf(
            roots, recorded, [ref.slug or "", *self.store.ref_cite_keys(ref.id)]
        )
        if path is None:
            return None, "the PDF is not on this node"
        on_recorded_leg = recorded and path in (
            Path(recorded),
            rebase_onto_local(recorded, roots),
        )
        if not on_recorded_leg:
            size = self.store.pdf_size_bytes(sha)
            if size is None or path.stat().st_size != size:
                return None, "the stored bytes no longer match the record"
        handle = _pa(ref)
        try:
            png, _page_count = render_page_png(path, page=page, clip=clip, dpi=dpi)
        except IndexError:
            raise BadInput(
                f"page {page} is past the end of {handle}'s PDF",
                next=f"{render_verb('get', None, id=str(handle), view='page_image', page=0)}",
            ) from None
        except (PrecisError, OSError, RuntimeError, ValueError) as e:
            return None, f"this node could not render the page ({type(e).__name__})"
        return png, ""

    def _chunk_page_hint(
        self,
        ref_id: int,
        chunk: Any,
        *,
        window: list[Any] | None = None,
        pages: dict[int, int] | None = None,
    ) -> tuple[int | None, bool]:
        """``(page, exact)`` — the 0-based PDF page a chunk's content sits
        on. Exact when a Marker ``page-N`` span inside the chunk's own
        text says so; approximate off the nearest neighbour span (within
        ``_PAGE_SPAN_WINDOW`` ords) or the TOC-anchor ``page_first``
        interpolation, in that order. ``pages`` is the precomputed
        ord→page_first map — passing it skips the per-chunk
        ``chunk_pages`` query on the fallback leg."""
        own = _page_spans(chunk.text)
        if own:
            return own[0], True
        if window is None:
            window = self.store.chunks.list_chunks_for_ref(
                ref_id,
                pos_range=(
                    max(0, chunk.ord - _PAGE_SPAN_WINDOW),
                    chunk.ord + _PAGE_SPAN_WINDOW,
                ),
            )
        nearest: tuple[int, int] | None = None  # (ord distance, page)
        for n in window:
            if n.ord == chunk.ord:
                continue
            spans = _page_spans(n.text)
            if not spans:
                continue
            # A *preceding* neighbour's closest span to this chunk is its
            # last; a following neighbour's is its first. Tuple order
            # prefers the lower page on a distance tie.
            cand = (
                abs(n.ord - chunk.ord),
                spans[-1] if n.ord < chunk.ord else spans[0],
            )
            if nearest is None or cand < nearest:
                nearest = cand
        if nearest is not None:
            return nearest[1], False
        if pages is not None:
            page = pages.get(chunk.ord)
        else:
            page = self.store.chunks.chunk_pages(ref_id, [chunk.ord]).get(chunk.ord)
        return (page, False) if page is not None else (None, False)

    def _figure_pointer_lines(
        self, ref: Ref, blocks: list[Any]
    ) -> dict[int, list[str]]:
        """Per-ord extra render lines giving a figure-ish chunk's pixels
        a door (gr520326): a ``figure image:`` crop link when the chunk —
        or the figure block next to a caption-only one — has an image in
        ``chunk_blobs``, else a ``page N of <pa>:`` pointer naming the
        ``page_image`` call.

        Qualifying chunks are ``figure``/``caption`` kinds and
        caption-only blocks (a legend with no body — the datasheet
        failure where a figure's pixels never landed). A read with no
        qualifying block pays nothing: the blob/page probes only run
        then.
        """
        qual = [
            b
            for b in blocks
            if b.chunk_kind in _FIGURE_CHUNK_KINDS or _is_caption_only_block(b.text)
        ]
        if not qual:
            return {}
        reach = sorted({o for b in qual for o in (b.ord - 1, b.ord, b.ord + 1)})
        blobs = self.store.chunks.image_blobs_for_ords(ref.id, reach)
        pages = self.store.chunks.chunk_pages(ref.id, [b.ord for b in qual])
        handle = _pa(ref)
        window: list[Any] | None = None
        out: dict[int, list[str]] = {}
        for b in qual:
            blob_ord = next(
                (o for o in (b.ord, b.ord - 1, b.ord + 1) if o in blobs),
                None,
            )
            if blob_ord is not None:
                cid, _sha, _mime = blobs[blob_ord]
                img_handle = (
                    handle_registry.try_format(ref.kind, cid, chunk=True)
                    or f"{ref.slug or handle}~{blob_ord}"
                )
                out[b.ord] = [
                    f"figure image: {img_handle} — "
                    f"{render_verb('get', None, id=str(handle), view='page_image', ord=blob_ord)}"
                ]
                continue
            page: int | None
            approx: bool
            if _page_spans(b.text):
                page, approx = _page_spans(b.text)[0], False
            else:
                if window is None:
                    lo = max(0, min(b.ord for b in qual) - _PAGE_SPAN_WINDOW)
                    hi = max(b.ord for b in qual) + _PAGE_SPAN_WINDOW
                    # When the read's own block list already covers the
                    # window (a whole-doc read with qualifiers at both
                    # ends), reuse it — a fresh range query would just
                    # refetch what ``blocks`` holds.
                    have = {blk.ord for blk in blocks}
                    if all(o in have for o in range(lo, hi + 1)):
                        window = [blk for blk in blocks if lo <= blk.ord <= hi]
                    else:
                        window = self.store.chunks.list_chunks_for_ref(
                            ref.id, pos_range=(lo, hi)
                        )
                page, exact = self._chunk_page_hint(
                    ref.id, b, window=window, pages=pages
                )
                approx = not exact
            if page is None:
                continue
            out[b.ord] = [
                f"page {'≈' if approx else ''}{page} of {handle}: "
                f"{render_verb('get', None, id=str(handle), view='page_image', page=page)}"
            ]
        return out

    def _generated_abstract(self, ref: Ref) -> str | None:
        """Text of the ref's labelled generated abstract chunk
        (``card_gen_abstract``, ``workers/gen_abstract.py``), or ``None``.
        Callers use it only when no publisher abstract is on file."""
        with self.store.pool.connection() as conn:
            row = conn.execute(
                "SELECT text FROM chunks WHERE ref_id = %s "
                "AND chunk_kind = 'card_gen_abstract' AND retired_at IS NULL "
                "LIMIT 1",
                (ref.id,),
            ).fetchone()
        text = str(row[0] or "").strip() if row else ""
        return text or None

    def _render_view(
        self, ref: Ref, view: str, *, args: dict[str, Any] | None = None
    ) -> Response:
        if view == "ops":
            return self._render_ops_view(ref, args)
        if view == "pdf_link":
            return self._render_pdf_link_view(ref, args)
        if view == "page_image":
            return self._render_page_image_view(ref, args)
        if view == "read_region":
            return self._render_read_region_view(ref, args)
        if view == "log":
            # Per-ref chronological event log across every subsystem
            # that writes to ref_events (chase, fetcher, provenance,
            # ingest). No source filter — for papers the cross-cutting
            # view is the useful one ("what's happened to this paper?").
            from precis.handlers._event_log_render import render_event_log

            return render_event_log(self.store, ref.id)
        if view == "abstract":
            abstract = (ref.meta or {}).get("abstract")
            if not abstract:
                generated = self._generated_abstract(ref)
                if generated:
                    # gr635825: the labelled generated summary — never
                    # presented as the publisher's abstract.
                    slug = ref.slug or "???"
                    body = (
                        f"# {slug} - abstract\n_{title_md(ref.title)}_\n\n"
                        f"_{GENERATED_LABEL}_\n\n{generated}"
                    )
                    abstract_steps = [
                        (
                            f"{render_verb('get', None, id=str(_pa(ref)), view='toc')}",
                            "see the TOC",
                        ),
                    ]
                    n_blocks = self.store.chunks.count_chunks(ref.id)
                    if n_blocks:
                        abstract_steps.append(
                            (
                                f"{render_verb('get', None, id=_pa(ref) + '~0..5')}",
                                "read the first 6 chunks to check the source text",
                            )
                        )
                    else:
                        first_blocks = _first_blocks_step(ref, n_blocks)
                        if first_blocks is not None:
                            abstract_steps.append(first_blocks)
                    body += render_next_section(abstract_steps)
                    return Response(body=body)
                # Empty result still teaches the next call shape:
                # the paper's body is reachable via TOC + chunk
                # ranges even when the publisher's abstract metadata
                # is missing. Without this trailer the bare
                # "no abstract on file" was a dead end (MCP critic
                # MINOR-C 2026-05-02).
                slug = ref.slug or "???"
                body = f"no abstract on file for {slug}"
                no_abstract_steps = [
                    (
                        f"{render_verb('get', None, id=str(_pa(ref)), view='toc')}",
                        "see the TOC and pick a section",
                    ),
                ]
                if self.store.chunks.count_chunks(ref.id):
                    no_abstract_steps += [
                        (
                            f"{render_verb('get', None, id=_pa(ref) + '~0..5')}",
                            "read the first 6 chunks (often include the abstract)",
                        ),
                        (
                            f"{render_verb('search', ref.kind, q='abstract', scope=str(_pa(ref)))}",
                            "search blocks within this paper",
                        ),
                    ]
                else:
                    # A body-less ref: every block scan is a dead end —
                    # the fetch-state row is the honest pointer.
                    first_blocks = _first_blocks_step(ref, 0)
                    if first_blocks is not None:
                        no_abstract_steps.append(first_blocks)
                body += render_next_section(no_abstract_steps)
                return Response(body=body)
            # Strip JATS XML namespace tags (<jats:title>, <jats:p>, …)
            # that some publishers leave in the metadata, then run the
            # entity unescape pipeline so ``&amp;`` lands as ``&``.
            # The MCP critic flagged the body-only response as missing
            # any affordance — add a slug header + Next: trailer so
            # the caller knows which paper they're reading and where
            # to go next. (MCP critic NIT — abstract has no header /
            # Next:.)
            cleaned = _clean_inline_text(_strip_jats(str(abstract)))
            slug = ref.slug or "???"
            title = title_md(ref.title)
            body = f"# {slug} - abstract\n_{title}_\n\n{cleaned}"
            abstract_next = [
                (
                    f"{render_verb('get', None, id=str(_pa(ref)), view='toc')}",
                    "see the TOC",
                ),
            ]
            if self.spec.corpus_role == "evidence":
                abstract_next.append(
                    (
                        f"{render_verb('get', None, id=str(_pa(ref)), view='bibtex')}",
                        "get the BibTeX entry",
                    )
                )
            body += render_next_section(abstract_next)
            return Response(body=body)

        if view == "toc":
            return self._render_toc(ref, scope=None)

        if view == "summaries":
            return self._render_summaries(ref)

        if view in ("bibtex", "ris", "endnote"):
            # F15: pre-fetch the DOI from ref_identifiers. The v2
            # schema moved DOI off ref.meta into its own table, but
            # _render_citation was still reading meta.get('doi') and
            # always finding None — so every bibtex looked like a
            # stub even when the data was fully populated.
            doi: str | None = None
            try:
                for scheme, value, _src in self.store.list_ref_identifiers(ref.id):
                    if scheme == "doi" and value:
                        doi = value
                        break
            except Exception:
                doi = None
            return Response(body=_render_citation(ref, style=view, doi=doi))

        if view == "health":
            return self._render_health(ref)

        if view == "abbrevs":
            return self._render_abbrevs(ref)

        if view == "bibliography":
            return self._render_bibliography(ref)

        if view == "refs":
            return self._render_refs(ref)

        if view == "si":
            return self._render_si(ref)

        if view == "claims":
            # Taproot claim hubs THIS paper grounds — not to be confused
            # with the patent kind's ``view='claims'`` (that one is the
            # patent's own legal claim set; different animal, same view
            # name, no collision since views are scoped per kind).
            return self._render_claims(ref)

        if view == "authors":
            return self._render_authors(ref)

        if view == "chunks":
            return self._render_chunk_stats(ref)

        if view == "sentences":
            # Ref-level: sentence spans are per-chunk, and the view exists
            # to verify a measure anchor on a specific chunk (gr716229) —
            # refuse and name the chunk-addressed form instead of
            # silently numbering the whole body into one huge read.
            raise BadInput(
                "view='sentences' is chunk-scoped — it numbers the "
                "sentences of one block so a measure span like 's3' can "
                "be checked before writing",
                next=(
                    f"{render_verb('get', None, id=_pa(ref) + '~<ord>', view='sentences')} over "
                    "the block the number prints on, or "
                    'get {"path": "paper/get", "id": "pc<id>", "view": "sentences"} '
                    "on a chunk handle from search"
                ),
            )

        if view == "tables":
            from precis.handlers._paper_tables import render_tables_view

            return render_tables_view(self.store, ref, args=args)

        if view == "figures":
            from precis.handlers._paper_tables import render_figures_view

            return render_figures_view(self.store, ref)

        if view == "comments":
            return self._render_comments_view(ref, args)

        if view == "corrections":
            return self._render_corrections_view(ref)

        if view == "measures":
            from precis.handlers._paper_measures import render_measures_view

            return render_measures_view(self.store, ref)

        if view == "tags":
            # The ref's tag set, one per line — the same read the
            # numeric-ref base serves (gr613470). The kind-level
            # axis/value counts stay on ``search(kind=K, view='tags')``;
            # 'meta' is the no-op alias onto the overview card
            # (gr551843) — a paper's biblio fields ARE its meta card.
            tags = self.store.tags_for(ref.id)
            lines = [f"# {_pa(ref)} — tags"]
            lines += [str(t) for t in tags] or ["(no tags)"]
            return Response(body="\n".join(lines))

        if view == "raw":
            from precis.handlers._raw_render import render_raw

            return Response(
                body=render_raw(
                    self.store,
                    ref,
                    self.store.tags_for(ref.id),
                    meta_key=(args or {}).get("meta_key"),
                ),
                result_count=1,
            )
        if view == "links":
            if (args or {}).get("reason") == "missing":
                from precis.handlers._links_missing_reason import render_missing_reasons

                return render_missing_reasons(
                    self.store,
                    kind=ref.kind,
                    id_arg=ref.public_id,
                    focus_ref_id=ref.id,
                    **(args or {}),
                )
            # Graph-completeness audit item 1 (OPEN-ITEMS.md 🕸️): paper
            # had no links view at all — ``related-to`` / ``cites`` /
            # ``cited-by`` edges on a paper (214 inbound related-to on
            # some refs, checked in prod) were invisible to an agent
            # reading it. Shares the render with every numeric-ref kind
            # (``handlers/_links_render.py``) rather than forking it.
            # args={'rel'|'of_kind'} narrow the graph; args={'limit'|
            # 'cursor'} page it — the footer's ``next:`` line carries the
            # exact continuation (gr627629).
            from precis.handlers._links_render import render_links_view
            from precis.utils.relations import validate_relation

            a = args or {}
            rel = a.get("rel")
            if rel is not None:
                rel = validate_relation(str(rel), store=self.store)
            of_kind = a.get("of_kind")
            return render_links_view(
                self.store,
                ref,
                sense=self.spec.kind,
                rel=rel,
                of_kind=str(of_kind) if of_kind is not None else None,
                limit=a.get("limit"),
                cursor=a.get("cursor"),
            )

        if view == "dependants":
            # Mutation review (gr626866): who relies on this paper —
            # the bounded rely-side walk every numeric-ref kind serves.
            # ``id_arg`` echoes the caller's own address (slug or
            # handle) so the printed continue-call pastes as-is.
            from precis.handlers._dependants_view import render_dependants_view

            return render_dependants_view(
                self.store,
                kind=self.spec.kind,
                sense=self.spec.kind,
                ref_id=ref.id,
                id_arg=str(ref.slug or ref.id),
                args=args,
            )

        if view == "status":
            # "State of this paper" asked on the get verb — the same
            # fetch-state table the batch get (``id=[…], view='status'``)
            # and ``search(view='status', ids=[…])`` already serve
            # (gr635828: callers kept guessing the door on a single id).
            return self._fetch_status_view([_pa(ref)])

        raise Unsupported(
            f"unknown view {view!r} for the paper kind",
            options=list(_SUPPORTED_VIEWS),
            next=f"see precis-paper-help - try views: {', '.join(_SUPPORTED_VIEWS)}",
        )

    def _render_chunk_stats(self, ref: Ref) -> Response:
        """``view='chunks'`` — chunk counts by ``chunk_kind`` and by
        ``section_path`` tail, plus total and body (``ord >= 0``)
        totals. The per-paper sizing read that used to need prod-psql
        (gr503059). ``id=[…]`` batches it through ``_get_batch``."""
        stats = self.store.chunks.chunk_stats_for_ref(ref.id)
        lines = [
            f"# {_pa(ref)} — chunks",
            f"total: {stats['total']} · body: {stats['body']}",
        ]
        if stats["by_kind"]:
            lines += ["", "by chunk_kind:"]
            lines += [f"  {k}: {n}" for k, n in stats["by_kind"].items()]
        if stats["by_section"]:
            lines += ["", "by section tail:"]
            lines += [f"  {t}: {n}" for t, n in stats["by_section"].items()]
        return Response(body="\n".join(lines), result_count=stats["total"])

    def _render_bibliography(self, ref: Ref) -> Response:
        """``view='bibliography'`` — citations referencing this paper.

        Walks the ``links`` table for ``cites`` edges whose
        destination is this paper (``links_for(ref_id,
        relation='cited-by')`` — the inverse-rewrite returns the
        ``cites`` rows from citation→paper). For each, pulls the
        citation ref and renders its claim, source handle, verbatim
        quote, and verifier confidence.

        Returns a "no citations on file" placeholder with recovery
        hints when no citations exist for this paper.
        """
        cite_links = self.store.links_for(ref.id, direction="in", relation="cites")
        slug = ref.slug or "???"

        if not cite_links:
            body = f"# {slug} bibliography — 0 citations on file"
            body += render_next_section(
                [
                    (
                        f"{render_verb('get', None, id=str(_pa(ref)), view='toc')}",
                        "browse segments to find drillable claims",
                    ),
                    (
                        'get {"path": "skill/get", "id": "precis-citation-help"}',
                        "how to file a verified citation",
                    ),
                ]
            )
            return Response(body=body)

        rows: list[dict[str, str]] = []
        first_citation_id: int | None = None
        for link in cite_links:
            citation = self.store.get_ref(kind="citation", id=link.src_ref_id)
            if citation is None:
                continue
            if first_citation_id is None:
                first_citation_id = citation.id
            meta = citation.meta or {}
            handle = meta.get("source_handle") or ""
            quote = _clean_inline_text(meta.get("source_quote") or "")
            quote = _excerpt(quote, limit=120)
            claim = _clean_inline_text(meta.get("claim") or citation.title or "")
            claim = _excerpt(claim, limit=80)
            confidence = meta.get("verifier_confidence")
            conf_str = f"{float(confidence):.2f}" if confidence is not None else "?"
            rows.append(
                {
                    "id": f"citation:{citation.id}",
                    "claim": claim,
                    "source": handle,
                    "conf": conf_str,
                    "quote": f'"{quote}"',
                }
            )

        head = f"# {slug} bibliography — {len(rows)} citation{'s' if len(rows) != 1 else ''}"
        body = (
            head
            + "\n\n"
            + render_agent_table(
                rows, schema=["id", "claim", "source", "conf", "quote"]
            )
        )
        # ``get(kind='citation', id=<N>)`` was an unquoted angle
        # placeholder — a SyntaxError, not even a valid template. The
        # table above always carries a real ``citation:<id>`` value
        # once ``rows`` is non-empty;
        # interpolate it as a proper literal instead.
        nav: list[tuple[str, str]] = []
        if first_citation_id is not None:
            nav.append(
                (
                    f"{render_verb('get', 'citation', id=first_citation_id)}",
                    "read one citation's full record (the verifier's caveats too)",
                )
            )
        nav.append(
            (
                'get {"path": "skill/get", "id": "precis-citation-help"}',
                "the verifier-workflow agent surface",
            )
        )
        body += render_next_section(nav)
        return Response(body=body)

    def _render_refs(self, ref: Ref) -> Response:
        """``view='refs'`` — the paper's OWN reference list.

        The mirror image of ``view='bibliography'`` (which lists the
        citation refs pointing AT this paper): ``refs`` walks OUT —
        the entries of the bibliography printed at the end of the
        paper. Primary read is ``paper_bib_entries`` (the ``bib_parse``
        worker's parse: real ``[N]`` markers, extracted fields, resolved
        DOI / held-ref identity); when no parsed entries are available,
        the view falls back to raw ``chunk_kind='references'`` chunks.
        Added because
        ``view='refs'`` was the most-guessed unsupported view on
        ``get(kind='paper')`` (gr725288).
        """
        slug = ref.slug or "???"
        pa = _pa(ref)
        entries = self.store.list_bib_entries(ref.id)
        if entries:
            rows: list[dict[str, str]] = []
            for e in entries:
                held = (
                    handle_registry.try_format("paper", e.held_ref_id)
                    if e.held_ref_id is not None
                    else None
                )
                rows.append(
                    {
                        "marker": f"[{e.marker}]",
                        "entry": _excerpt(_clean_inline_text(e.raw_text), limit=160),
                        "doi": e.doi or "",
                        "held": held or "",
                    }
                )
            head = (
                f"# {pa} — refs: {len(rows)} bibliography "
                f"entr{'ies' if len(rows) != 1 else 'y'}"
            )
            body = (
                head
                + "\n\n"
                + render_agent_table(rows, schema=["marker", "entry", "doi", "held"])
            )
            body += render_next_section(
                [
                    (
                        f"{render_verb('get', None, id=str(_pa(ref)), view='bibliography')}",
                        "the INBOUND list — citations of this paper, not its own list",
                    ),
                    (
                        'get {"path": "semanticscholar/get", "id": "refs:<doi>"}',
                        "an unheld paper's reference list via the S2 graph",
                    ),
                ]
            )
            return Response(body=body, result_count=len(rows))

        # Fallback: raw references chunks, rendered with their chunk
        # handles so each entry stays addressable.
        chunks = self.store.chunks.list_chunks_for_ref_by_kind(ref.id, "references")
        if chunks:
            lines = [
                f"# {slug} — raw references ({len(chunks)} chunk"
                f"{'s' if len(chunks) != 1 else ''})"
            ]
            for b in chunks:
                lines.append("")
                lines.append(
                    f"# {handle_registry.chunk_head_label(ref.kind, b.id, b.ord, ref.slug)}"
                )
                lines.append(_render_block_body(slug, b.ord, b.text))
            return Response(body="\n".join(lines), result_count=len(chunks))

        body = f"no reference list on file for {pa}"
        body += render_next_section(
            [
                (
                    f"{render_verb('get', None, id=str(_pa(ref)), view='toc')}",
                    "the reference section may not be segmented yet — browse the tail blocks",
                ),
                (
                    'get {"path": "semanticscholar/get", "id": "refs:<doi>"}',
                    "the same paper's reference list via the S2 graph",
                ),
            ]
        )
        return Response(body=body, result_count=0)

    def _render_si(self, ref: Ref) -> Response:
        """``view='si'`` — the paper's supplementary-information records.

        Parent side lists the live SI refs (``part-of`` edges stamped
        ``role='supplement'``) with their handles; SI side names the
        parent and the cite-as-parent rule. Mirrors what the default
        overview's one-liner already summarises, as the dedicated read
        callers kept guessing (gr725288).
        """
        from precis.store.si_links import supplement_children, supplement_parent

        slug = ref.slug or "???"
        if ref.pdf_role == "supplement":
            with self.store.pool.connection() as conn:
                parent = supplement_parent(conn, ref.id)
            if parent is None:
                body = f"# {slug} — SI record, no live parent on file"
            else:
                p = (
                    handle_registry.try_format("paper", parent[0])
                    or parent[1]
                    or str(parent[0])
                )
                body = (
                    f"# {slug} — supplementary information\n"
                    f"parent: {p} — cite as {p}, never as {slug}"
                )
                body += render_next_section(
                    [
                        (
                            f"{render_verb('get', None, id=str(p), view='si')}",
                            "the parent's own SI list",
                        ),
                    ]
                )
            return Response(body=body, result_count=1 if parent is not None else 0)

        meta = ref.meta or {}
        with self.store.pool.connection() as conn:
            kids = supplement_children(conn, ref.id)
        lines = [f"# {slug} — supplementary information"]
        result_count = 0
        if kids:
            rows = []
            for rid, cite_key, title in kids:
                held = handle_registry.try_format("paper", rid)
                rows.append(
                    {
                        "si": held or str(rid),
                        "cite_key": cite_key or "",
                        "title": _excerpt(_clean_inline_text(title), limit=100),
                    }
                )
                result_count += 1
            lines += ["", render_agent_table(rows, schema=["si", "cite_key", "title"])]
            lines.append("")
            lines.append("cite an SI record as its parent paper, never directly")
        else:
            lines.append("none ingested")
        for item in meta.get("si_skipped") or []:
            if isinstance(item, dict) and item.get("url"):
                lines.append(
                    f"supplement exists, not ingested "
                    f"({item.get('reason') or 'non_pdf'}): {item['url']}"
                )
        body = "\n".join(lines)
        if not kids:
            body += render_next_section(
                [
                    (
                        f"{render_verb('put', 'paper', id=str(slug), mode='fetch-si')}",
                        "queue an SI fetch for this paper",
                    ),
                ]
            )
        return Response(body=body, result_count=result_count)

    def _render_claims(self, ref: Ref) -> Response:
        """``view='claims'`` — the Taproot claim hubs THIS paper grounds
        (an inbound ``establishes``/``corroborates``/``contradicts``
        evidence edge), i.e. "what claims does this paper ground?". This
        is a *different* ``view='claims'`` than the patent kind's (a
        patent's own legal claim set) — the name collides across kinds
        only in spelling, never in dispatch, since views are looked up
        per ``self.spec.kind``.

        Reads :func:`~precis.taproot.lookup.hubs_grounded_by_paper` with
        ``require_pub_id=False`` — unlike the cite-time nudge
        (``_draft_lint.pc_cite_claim_hub_hint``, which wants only citable
        hubs), a hub this paper grounds but not yet assigned a ``pub_id``
        is exactly the mint-frontier signal a reader here wants, not
        noise to hide. ``pub_id`` itself never renders in this table
        (the read-for-question loop (skill precis-read-for-question) slice 2: skills already
        tell authors to cite ``[fi<id>]``, never the pub_id placeholder) —
        an unassigned one still surfaces the hub, just without a column
        naming the gap.

        Posture (``state``/``support``/``flags``) comes from
        ``handlers/finding.py::_posture_cells`` over one batched
        ``hub_rows(ref_ids=[...])`` call — reused rather than a second
        posture rendering, so the two surfaces can't drift apart.
        ``role`` is the evidence relation this paper's own edge carries,
        so a paper that CONTRADICTS a hub reads distinctly from one that
        establishes/corroborates it.
        """
        from precis.handlers.finding import _posture_cells
        from precis.nanopub.overview import hub_rows
        from precis.taproot.lookup import hubs_grounded_by_paper

        slug = ref.slug or "???"
        hubs = hubs_grounded_by_paper(self.store, ref.id, require_pub_id=False)
        if not hubs:
            body = f"# {slug} — no claim hubs"
            body += render_next_section(
                [
                    (
                        f"{render_verb('put', 'finding', title='<claim sentence>', supporters=[{'paper': str(_pa(ref)), 'source_handle': '<pc_id>'}])}",
                        "mint a claim hub grounded in this paper — "
                        f"get a pc<id> chunk handle from "
                        f"{render_verb('get', None, id=str(_pa(ref)), view='toc')} or any chunk read",
                    ),
                ]
            )
            return Response(body=body)

        postures = {
            row.ref_id: row
            for row in hub_rows(self.store, ref_ids=[h["hub_ref_id"] for h in hubs])
        }
        rows: list[dict[str, str]] = []
        hub_handles: list[str] = []
        for h in hubs:
            hub_handle = handle_registry.format_handle("finding", h["hub_ref_id"])
            hub_handles.append(hub_handle)
            claim = _excerpt(_clean_inline_text(h["claim"] or ""), limit=80)
            cells = _posture_cells(postures.get(h["hub_ref_id"]))
            rows.append(
                {
                    "hub": f"[{hub_handle}]",
                    "role": h["role"],
                    "claim": claim,
                    **cells,
                }
            )

        head = f"# {slug} — {len(rows)} claim hub(s) grounded"
        table = render_agent_table(
            rows,
            schema=["hub", "role", "claim", "state", "support", "flags"],
        )
        body = f"{head}\n\n{table}"
        body += render_next_section(
            [
                (
                    f"{render_verb('get', 'finding', id=str(hub_handles[0]))}",
                    "read one hub's full evidence graph",
                ),
            ]
        )
        return Response(body=body)

    def _render_authors(self, ref: Ref) -> Response:
        """``view='authors'`` — the ``paper_authors`` byline table
        (precis.utils.authors module docstring): position, display name,
        source tier chip, a ``✓ verified <date>`` mark when ORCID has
        cross-checked the row, and the three per-author links (ORCID —
        iD + the ``oi<id>`` node handle when a ``kind='orcid'`` node is
        linked, OpenAlex, Google Scholar name search), plus the
        paper-level Scholar lookup (DOI-keyed when a DOI is on file).

        Tier ladder (highest wins on a subsequent write, `human` always
        wins): ``orcid`` > ``crossref``/``openalex``/``s2`` >
        ``pdf``/``legacy`` > ``human`` (human is not "highest tier" by
        provenance quality — it wins by the write-time guard in
        :func:`~precis.store._refs_ops.project_paper_authors`, not by
        rank here). Empty table (no byline on file) renders a one-line
        hint pointing at the edit affordance instead of a bare table.
        """
        slug = ref.slug or "???"
        rows = self.store.get_paper_authors(ref.id)
        doi: str | None = None
        try:
            for scheme, value, _src in self.store.list_ref_identifiers(ref.id):
                if scheme == "doi" and value:
                    doi = value
                    break
        except Exception:
            doi = None

        if not rows:
            body = f"# {slug} — no authors on file"
            body += render_next_section(
                [
                    (
                        f"{render_verb('edit', 'paper', id=str(_pa(ref)), authors=['Family, Given'])}",
                        "add the byline (one 'Family, Given [ORCID]' line per author)",
                    ),
                ]
            )
            return Response(body=body)

        table_rows: list[dict[str, str]] = []
        for row in rows:
            name = author_display(entry_from_author_row(row)) or row.get("name_raw", "")
            verified = ""
            if row.get("verified_at"):
                verified = f"✓ verified {row['verified_at'].date().isoformat()}"
            links = author_links(row, doi=doi, title=title_plain(ref.title))
            node = ""
            if row.get("person_ref_id") is not None:
                node = handle_registry.format_handle("orcid", row["person_ref_id"])
            table_rows.append(
                {
                    "pos": str(row["position"]),
                    "name": name,
                    "source": row.get("source") or "",
                    "verified": verified,
                    "orcid": links.get("orcid", ""),
                    "node": node,
                    "openalex": links.get("openalex", ""),
                    "scholar": links.get("scholar", ""),
                }
            )
        head = f"# {slug} — {len(table_rows)} author(s)"
        table = render_agent_table(
            table_rows,
            schema=[
                "pos",
                "name",
                "source",
                "verified",
                "orcid",
                "node",
                "openalex",
                "scholar",
            ],
        )
        body = f"{head}\n\n{table}"
        scholar = paper_scholar_link(doi, title_plain(ref.title))
        if scholar:
            body += f"\n\nPaper-level Scholar lookup: {scholar}"
        body += render_next_section(
            [
                (
                    f"{render_verb('edit', 'paper', id=str(_pa(ref)), authors=['Family, Given M. [0000-0002-1825-0097]'])}",
                    "correct the byline (human edits always win over a later "
                    "tier's re-resolution)",
                ),
            ]
        )
        return Response(body=body)

    def _render_abbrevs(self, ref: Ref) -> Response:
        """F20: render the per-paper abbreviation legend.

        Reads ``ref.meta['abbrevs']`` (populated lazily by the
        chunk_keywords worker via Schwartz-Hearst over the body text).
        Renders alphabetical TOON ``{short	long}``. Empty-paper case
        gets a placeholder + a pointer at the worker.
        """
        slug = ref.slug or "???"
        meta = ref.meta or {}
        abbrevs = meta.get("abbrevs") or {}
        if not abbrevs:
            body = (
                f"# {slug} — no abbreviations detected yet\n\n"
                "Detection runs on the first chunk_keywords worker pass "
                "over this paper. Either the worker hasn't run yet, or "
                "the body text contains no ``long form (SHORT)`` "
                "patterns that Schwartz-Hearst recognises."
            )
            return Response(body=body)
        # Normalise: legacy entries are plain strings, newer ones
        # may be ``{long, first_at}`` envelopes. Render to plain dict
        # for sorting + table rendering.
        flat: dict[str, str] = {}
        for short, val in abbrevs.items():
            if isinstance(val, str):
                flat[short] = val
            elif isinstance(val, dict) and "long" in val:
                flat[short] = str(val["long"])
        rows = [{"short": short, "long": flat[short]} for short in sorted(flat)]
        head = f"# {slug} — {len(rows)} abbreviation(s)"
        table = render_agent_table(rows, schema=["short", "long"])
        return Response(body=f"{head}\n\n{table}")

    def _render_health(self, ref: Ref) -> Response:
        """Phase 5 shim: ``view='health'`` on a paper ref.

        Looks up the paper's DOI from ``ref_identifiers``, then
        delegates to the provenance kind's ``check_doi`` so agents
        that already have a slug don't have to do the slug→DOI
        lookup themselves. The full markdown report comes back via
        ``render_single`` — same shape as
        ``get(kind='provenance', id='<doi>')``.

        Edge cases:
        - **Paper has no DOI on file** (preprints from venues
          Crossref doesn't index, book chapters, hand-ingested
          records). We surface a clear error rather than silently
          succeeding — provenance is meaningless without a DOI.
        """
        from precis.handlers._provenance_report import render_single
        from precis.ingest.provenance import check_doi

        # Pull all known identifiers for this ref; pick the DOI.
        try:
            aliases = self.store.list_ref_identifiers(ref.id)
        except Exception as exc:
            raise BadInput(
                f"paper view='health': cannot read identifiers for {ref.slug}: {exc}",
                next=f"{render_verb('get', None, id=str(_pa(ref)), view='bibtex')}",
            ) from exc

        doi: str | None = None
        for scheme, value, _source in aliases:
            if scheme == "doi" and value:
                doi = value
                break

        if doi is None:
            slug = ref.slug or "???"
            raise BadInput(
                f"paper view='health': no DOI on file for {slug} — "
                "provenance checks require a DOI",
                next=f"{render_verb('get', None, id=str(_pa(ref)), view='abstract')}",
            )

        # Inherit the mailto convention from settings, same as the
        # provenance handler.
        mailto = settings.get_str("contact.crossref_mailto")
        result = check_doi(doi, store=self.store, mailto=mailto)
        return Response(body=render_single(result))

    def _read_chunk_range(self, ref: Ref, lo: int, hi: int) -> list[ChunkRow]:
        if lo == hi and lo < 0:
            # Synthetic card-variant chunk (title/authors/abstract/combined,
            # ord<0) — ``list_chunks_for_ref`` excludes ``ord<0`` by design
            # (a body range/TOC scan shouldn't pick up derived search
            # chunks), so route a single exact-ord card fetch through
            # ``get_chunk`` instead, which carries no such restriction.
            # ``(ref_id, ord)`` is a genuine unique key
            # (``chunks_ref_id_ord_key``), so this isn't a lossy
            # ord round-trip: the ord in a search-emitted ``pc<id>``
            # handle always resolves back to the same row. gr334152.
            card = self.store.chunks.get_chunk(ref.id, pos=lo)
            blocks = [card] if card is not None else []
        else:
            blocks = self.store.chunks.list_chunks_for_ref(ref.id, pos_range=(lo, hi))
        if not blocks:
            raise _blocks_range_not_found(self.store, ref, lo, hi)
        return blocks

    def _render_chunks(self, ref: Ref, chunk: tuple[int, int]) -> Response:
        lo, hi = chunk
        blocks = self._read_chunk_range(ref, lo, hi)
        # Figure-and-caption coalescing: when a single-block request
        # lands on an image-only block, fetch the next block too so the
        # caller sees the caption in the same response. Without this an
        # agent gets just ``![](_page_19_Figure_1.jpeg)`` — no number,
        # no caption, and a relative URL that nothing serves.
        # (MCP critic MAJOR — figure block returns image marker with no
        # caption.)
        if len(blocks) == 1 and lo == hi and _is_image_only_block(blocks[0].text):
            tail = self.store.chunks.list_chunks_for_ref(
                ref.id, pos_range=(hi + 1, hi + 1)
            )
            if tail and _looks_like_caption(tail[0].text):
                blocks = [*blocks, *tail]
                hi = tail[0].ord

        lines: list[str] = []
        banner = _paper_banner(ref, store=self.store)
        if banner:
            lines.append(banner)
            lines.append("")
        pointers = self._figure_pointer_lines(ref, blocks)
        has_glyph_caveat = glyph_suspected(ref.meta)
        # Correction records (gr724751) render under the passage they
        # cover; matching is span-anchored so a record survives a body
        # re-extraction that mints fresh chunk handles.
        corrections = self.store.corrections.for_ref(ref.id)
        pages = (
            self.store.corrections.chunk_pages(ref.id, [b.id for b in blocks])
            if corrections
            else {}
        )
        block_spans: list[tuple[int, int]] = []  # (ord, end line index)
        for b in blocks:
            # head each chunk with its computed handle plus the ~ord it
            # hides (``pc<id> ~<ord>``, gr520328); the legacy ``slug~pos``
            # stays only for a kind with no chunk code.
            lines.append(
                f"# {handle_registry.chunk_head_label(ref.kind, b.id, b.ord, ref.slug)}"
            )
            covering = tuple(
                c for c in corrections if c.matches(b.text, pages.get(b.id))
            )
            lines.extend(_passage_glyph_warning(b, has_glyph_caveat, covering))
            lines.append(_render_block_body(ref.slug or "???", b.ord, b.text))
            lines.extend(_passage_correction_lines(covering))
            lines.extend(pointers.get(b.ord, ()))
            # Citation-chunk-grounding Part 3 (the sidecar render): capped, expand-on-request
            # sidecars of this chunk's verified `cites` verdicts, when any
            # exist — outbound ("this chunk cites …", src_pos) and inbound
            # ("this chunk is cited by …", dst_pos) are two small sections,
            # not one table, since a chunk can carry both at once. Gated
            # behind the same dark switch as the inbound chase that produces
            # the data (nothing to show until it's on).
            from precis.workers.inbound_chase import inbound_chase_enabled

            if inbound_chase_enabled(store=self.store):
                from precis.handlers._citer_sidecar import (
                    render_cited_by_sidecar,
                    render_citer_sidecar,
                )

                sidecar = render_citer_sidecar(self.store, ref, b.ord)
                if sidecar:
                    lines.append(sidecar.lstrip("\n"))
                cited_by_sidecar = render_cited_by_sidecar(self.store, ref, b.ord)
                if cited_by_sidecar:
                    lines.append(cited_by_sidecar.lstrip("\n"))
            lines.append("")
            block_spans.append((b.ord, len(lines)))

        # Next: trailer — focused context + adjacent ranges + parent toc +
        # citation. Use the actual block count so the hint never points
        # off the end. Degenerate single-block ranges render as ``~N``
        # rather than ``~N..N``: the MCP critic flagged ``~77..77`` as
        # training the wrong call shape — agents who saw a "range" hint
        # then extrapolated ``~5..5`` for unrelated singletons later.
        # The canonical single-block form is ``~N``. (Critic MINOR m6.)
        #
        # Single-block reads also widen the forward suggestion into a
        # range so a "next chunk" hint doesn't train a linear ~N → ~N+1
        # → ~N+2 sequential scan (observed pattern: agent reading
        # gerfen2011~13 through ~21 one-by-one across ~10 LLM turns
        # @ ~3min/turn when a single ~13..21 range read would have
        # finished in one).
        total = self.store.chunks.count_chunks(ref.id)
        nav: list[tuple[str, str]] = []
        single_block = lo == hi

        # A single-block read landed on a known passage — lead with the
        # focused reads, not a whole-document detour (gr621056):
        #
        # 1. Chunk fisheye — this passage with its surrounding context:
        #    the eye chunk verbatim inside its cluster, neighbours as
        #    previews, the rest of the paper as a map. Only a body
        #    chunk (ord>=0) sits in a cluster; a synthetic card chunk
        #    (ord<0) has no focused read, so it keeps the routes below.
        # 2. In-paper semantic search — for a *different* section (the
        #    methods/results a local window can't reach), scoped search
        #    beats reading sequentially. The same fused
        #    lexical+embedding index used by cross-paper search applies
        #    here, just narrowed to one paper.
        #
        # The whole-paper TOC drops to a fallback row below the forward
        # read: still the structural map when position isn't yet known,
        # no longer the promoted first move for local inspection.
        if single_block:
            if lo >= 0:
                pc = handle_registry.try_format(ref.kind, blocks[0].id, chunk=True)
                if pc is not None:
                    nav.append(
                        (
                            f"{render_verb('get', None, id=str(pc), extent='fisheye')}",
                            "read this passage with its surrounding context",
                        )
                    )
            nav.append(
                (
                    f"{render_verb('search', ref.kind, q='your query', scope=str(_pa(ref)))}",
                    "search inside this paper "
                    "(fused lexical+embedding) - usually beats paging",
                )
            )

        # Forward read is always a range — never advertise a bare
        # ``~N+1`` single-block hint. Single-block reads widen to a
        # 5-block window; range reads widen to the same size as the
        # current read. Backward navigation ("previous chunk") and
        # range-scoped TOC are dropped: the former is rarely the
        # right next move when reading forward, and a TOC scoped to
        # a small range usually has at most one section header — both
        # waste tokens in every chunk response.
        if hi + 1 < total:
            span = 5 if single_block else (hi - lo + 1)
            n_next = min(span, total - 1 - hi)
            # Absolute range off the same record handle as the trailer's
            # other hints (``pa<id>~26..28``) — a reader who just fetched
            # ``~23..25`` can verify it at a glance. The relative form this
            # replaces (``pc<id>+1..3``) was arithmetically equivalent but
            # anchored on an opaque chunk id, and read as off-by-something
            # even to a careful human; a hint must be checkable from the
            # response it rides on. ``resolve_relative`` still accepts the
            # relative shape as input — it's just no longer advertised.
            nxt_lo, nxt_hi = hi + 1, hi + n_next
            hint_id = (
                f"{_pa(ref)}~{nxt_lo}..{nxt_hi}"
                if nxt_hi > nxt_lo
                else f"{_pa(ref)}~{nxt_lo}"
            )
            nav.append(
                (
                    f"{render_verb('get', None, id=str(hint_id))}",
                    f"next {n_next} chunks" if n_next > 1 else "next chunk",
                )
            )
        # Whole-paper TOC — the structural map. A range read's escape
        # hatch; a known-chunk read's whole-document fallback (the
        # focused reads above cover the local question).
        nav.append(
            (
                f"{render_verb('get', None, id=str(_pa(ref)), view='toc')}",
                "see the full TOC" if not single_block else "map the whole paper",
            )
        )
        if self.spec.corpus_role == "evidence":
            nav.append(
                (
                    f"{render_verb('get', None, id=str(_pa(ref)), view='bibtex')}",
                    "get the BibTeX entry",
                )
            )
        trailer = render_next_section(nav)

        # Transport-cap fit: an explicit ~A..B range gets everything it
        # asked for unless PRECIS_MAX_BODY_BYTES itself binds — then the
        # leading whole blocks plus the remaining range's own address
        # (an address, not a cursor). The trailer is priced into the cut
        # so the chokepoint never truncates a second time and doubles
        # the rest: line. A lone over-cap block falls through to the
        # chokepoint's line fit.
        from precis._result_budget import _env_cap, body_bytes

        frame_cap = _env_cap("PRECIS_MAX_BODY_BYTES", 24576)
        if len(block_spans) > 1 and body_bytes("\n".join(lines) + trailer) > frame_cap:
            budget = frame_cap - len(trailer.encode("utf-8")) - 140  # rest: line
            used, cut_end, next_ord = 0, 0, None
            prev = 0
            for ord_, end_idx in block_spans:
                seg = body_bytes("\n".join(lines[prev:end_idx]))
                if used and used + seg > budget:
                    next_ord = ord_
                    break
                used += seg
                cut_end = end_idx
                prev = end_idx
            if next_ord is not None:
                rest = (
                    f"{_pa(ref)}~{next_ord}..{hi}"
                    if next_ord != hi
                    else f"{_pa(ref)}~{next_ord}"
                )
                lines = lines[:cut_end] + [
                    f"… cut at PRECIS_MAX_BODY_BYTES — rest: {render_verb('get', None, id=str(rest))}"
                ]

        body = "\n".join(lines).rstrip() + trailer
        # gr739333 tier (c): a run of source chunks gets one <run>
        # wrapper — the one-line chunk heads inside stay unchanged.
        body = record_frame.frame_run(body, label=_pa(ref))
        return Response(body=body)

    def _render_sentences_view(
        self,
        ref: Ref,
        chunk: tuple[int, int],
        s_window: tuple[int, int | None] | None = None,
    ) -> Response:
        """``view='sentences'`` — the numbered-sentence read of the
        ``~N`` / ``~A..B`` selection (gr716229, gr725288). Block fetch is
        :meth:`_read_chunk_range` (the single exact-ord card fetch routes
        around the ``ord < 0`` exclusion); the render lives in
        :mod:`precis.handlers._paper_sentences`. ``s_window`` is the
        chunk-local span window of the resumable ``/sA..B`` form. The
        banner and glyph warnings ride along so a sentence quoted from
        this read keeps its source caveats (gr725288)."""
        from precis.handlers._paper_sentences import render_sentences_view

        lo, hi = chunk
        blocks = self._read_chunk_range(ref, lo, hi)
        banner = _paper_banner(ref, store=self.store)
        caveat = glyph_suspected(ref.meta)
        corrections = self.store.corrections.for_ref(ref.id)
        pages = (
            self.store.corrections.chunk_pages(ref.id, [b.id for b in blocks])
            if corrections
            else {}
        )
        covered = {
            b.id: tuple(c for c in corrections if c.matches(b.text, pages.get(b.id)))
            for b in blocks
        }
        warnings = {
            b.id: _passage_glyph_warning(b, caveat, covered[b.id]) for b in blocks
        }
        record_lines = {b.id: _passage_correction_lines(covered[b.id]) for b in blocks}
        return render_sentences_view(
            ref,
            blocks,
            lo=lo,
            hi=hi,
            s_window=s_window,
            banner=banner,
            glyph_warnings=warnings,
            correction_lines=record_lines,
        )

    def accepted_views(self, *, id: Any = None) -> list[str]:
        # F3: single source of truth for paper views. Was previously
        # a hand-curated subset that contradicted ``_SUPPORTED_VIEWS``
        # — ``slug`` was advertised here but had no dispatch arm, and
        # ``ris``/``endnote``/``health`` were dispatched but not
        # advertised, so the agent couldn't discover them. Mirroring
        # ``_SUPPORTED_VIEWS`` directly removes the drift.
        return list(_SUPPORTED_VIEWS)

    def chunks_for_toc(self, ref: Any) -> ChunksForToc:
        """Adapter for the generic TOC renderer.

        Fetches every block of the paper (with embeddings) once,
        plus the H1/H2 structure detected by
        :func:`_paper_toc.detect_heading`. The TOC renderer caches
        on ref_id + chunker/embedder versions, so this method's
        cost amortises across repeated TOC views of the same paper.
        """
        from precis.handlers._paper_toc import detect_heading

        blocks = self.store.chunks.list_chunks_for_ref(ref.id, with_embedding=True)
        if not blocks:
            return ChunksForToc(
                chunks_text=(),
                embeddings=None,
                h2_boundaries=(),
            )
        # Sort by pos to guarantee reading order.
        blocks = sorted(blocks, key=lambda b: b.ord)
        chunks_text = tuple(b.text for b in blocks)
        # Canonical positions = block.ord so TOC handles (slug~N)
        # resolve via ``get(id='slug~<pos>')``. Skipping this would
        # leave handles using list indices and break search-hit
        # cluster lookups when block.ord has gaps.
        positions = tuple(b.ord for b in blocks)

        # Per-block embeddings — None when any block lacks one
        # (mixed corpus or partial reingest). The renderer falls
        # back to H2 / flat listing when embeddings is None.
        if all(b.embedding is not None for b in blocks):
            embeddings: tuple[tuple[float, ...], ...] | None = tuple(
                tuple(b.embedding) for b in blocks if b.embedding is not None
            )
        else:
            embeddings = None

        # H2 boundaries: detect headings in each block, then walk
        # to assign each H1/H2 a (start, end) span. We treat both
        # H1 and H2 as section markers for TOC purposes — the
        # generic renderer just needs "where do natural sections
        # start and end" not the H1-vs-H2 hierarchy.
        #
        # Filter out journal-template "headings" (``PAPER``, ``View
        # Article Online``, ``Broader context``, ``Article info``,
        # …). These come from the markdown ingester picking up
        # journal page chrome as H1/H2 — they're not real sections
        # and they confuse the TOC's H2-mode policy (one of them
        # often expands to cover the entire body because the real
        # body sections aren't marked with markdown headings).
        # Round-2 picky #3 / cai23 verification 2026-05-31.
        headings: list[tuple[int, str]] = []
        for b in blocks:
            h = detect_heading(b)
            if h is None or h.level not in (1, 2):
                continue
            if _is_journal_template_heading(h.title):
                continue
            headings.append((b.ord, h.title))

        h2_boundaries: list[tuple[int, int, str]] = []
        for i, (start, title) in enumerate(headings):
            end = headings[i + 1][0] - 1 if i + 1 < len(headings) else blocks[-1].ord
            h2_boundaries.append((start, end, title))

        return ChunksForToc(
            chunks_text=chunks_text,
            embeddings=embeddings,
            h2_boundaries=tuple(h2_boundaries),
            positions=positions,
            chunker_version=_PAPER_CHUNKER_VERSION,
            embedder_name=getattr(self.embedder, "model", "unknown"),
            embedder=self.embedder,
        )

    def _render_summaries(
        self, ref: Ref, *, scope: tuple[int, int] | None = None
    ) -> Response:
        """``view='summaries'`` — per-chunk summary list for the whole body,
        or for one chunk range when ``get`` carries a ``~A..B`` selector
        (gr714541).

        One row per body chunk: its ``ord`` handle, the ``llm-v1`` summary
        (``chunk_summaries``), and the KeyBERT keyword string. This is the
        agent-surface twin of the web reader's Semantic/Keyword rapid-nav
        list (both read :meth:`Store.chunk_llm_summaries_for_ref`).

        The ``summary`` column is often empty — ``llm_summarize`` coverage
        is a deliberate trickle — so ``keywords`` is the always-present
        fallback the reader falls back to. For a clustered overview use
        ``view='toc'``; for a chunk's full text use ``get(id='pa<id>~N')``.
        """
        summaries = self.store.chunks.chunk_llm_summaries_for_ref(
            ref.id, pos_range=scope
        )
        if not summaries:
            if scope is not None:
                raise _blocks_range_not_found(self.store, ref, scope[0], scope[1])
            return Response(
                body=(
                    f"# {_pa(ref)} — no body chunks to summarise\n\n"
                    "The chunker hasn't produced any body chunks for this paper."
                )
            )
        # Row size = the chunk's stored text bytes — one bulk length
        # read per view, keyed by ord.
        chunk_sizes: dict[int, int] = {}
        with self.store.pool.connection() as conn:
            for o, n in conn.execute(
                "SELECT ord, octet_length(text) FROM chunks "
                "WHERE ref_id = %s AND ord = ANY(%s) AND retired_at IS NULL",
                (ref.id, [g["ord"] for g in summaries]),
            ).fetchall():
                chunk_sizes[int(o)] = int(n)
        rows = [
            {
                "handle": f"{_pa(ref)}~{g['ord']}",
                "summary": g["summary"] or "—",
                "keywords": g["keywords"] or "—",
                "size": _size_cell(chunk_sizes.get(int(g["ord"]), 0)),
            }
            for g in summaries
        ]
        n_summ = sum(1 for g in summaries if g["summary"])
        head = (
            f"# {_pa(ref)} summaries — {len(rows)} chunks, {n_summ} with an llm summary"
        )
        if scope is not None:
            head += f" (range ~{scope[0]}..{scope[1]})"
        table = render_agent_table(
            rows, schema=["handle", "summary", "keywords", "size"]
        )
        body = f"{head}\n\n{table}"
        banner = _paper_banner(ref, store=self.store)
        if banner:
            body = f"{banner}\n\n{body}"
        return Response(body=body)

    def _render_toc(
        self,
        ref: Ref,
        *,
        scope: tuple[int, int] | None,
    ) -> Response:
        """Render the smart TOC, optionally scoped to a block range.

        Phase B integration 2026-05-31: replaced the H1/H2-only
        ``build_toc`` renderer with the unified
        :mod:`precis.utils.toc` renderer (TextTiling-style embedding
        segmentation, H2-first fallback, per-segment RAKE, shared-
        phrases footer, abbreviation legend). The old ``build_toc``
        / ``render_toc`` path is retained for callers that need
        explicit H1-hierarchy rendering — see git log.
        """
        # Dynamic clustering at request time over per-chunk keywords
        # (``chunks.keywords``, populated by the chunk_keywords worker).
        # See :mod:`precis.utils.toc_db` for the algorithm.
        body = render_from_store(
            store=self.store,
            ref_id=ref.id,
            # emit the universal record handle (``pa<id>``) so
            # every row + drill-in hint is a copy-pasteable get id. The
            # legacy ``kind:slug~pos`` form was unparseable on input.
            handle=_pa(ref),
            kind=self.spec.kind,
            scope=scope,
            # Only the top-level (unscoped) TOC carries the readiness
            # line — a drill-down sub-TOC is the same document, so
            # re-querying the same corpus-wide embed/summarize backlog
            # on every recursive drill would be redundant DB load for
            # a number that hasn't changed.
            readiness_line=_toc_readiness_line(self.store, ref.id)
            if scope is None
            else None,
        )
        if scope is None and self.spec.kind == "paper":
            fragment = _fragment_warning(self.store, ref.id)
            if fragment:
                body = f"{fragment}\n\n{body}"
        banner = _paper_banner(ref, store=self.store)
        if banner:
            body = f"{banner}\n\n{body}"
        return Response(body=body)

    def _render_list_papers(self) -> Response:
        # Cap the page at 50 — production corpora can be 1000s of papers
        # and a flat dump blows the agent's context. We expose the total
        # count and a search affordance so the agent has somewhere to go.
        limit = 50
        refs = self.store.list_refs(kind=self.spec.kind, limit=limit)
        total = self.store.count_refs(kind=self.spec.kind)
        if not refs:
            return Response(body=self._empty_corpus_message)
        suffix = "" if total <= limit else f" of {total}"
        # Surface total corpus depth so the agent doesn't have to
        # estimate chunk volume from per-paper counts (#38683).
        total_chunks = self.store.chunks.count_chunks_for_kind("paper")
        lines = [
            f"# {len(refs)} paper{'s' if len(refs) != 1 else ''}{suffix}"
            f"  ({total_chunks} chunks)"
        ]
        rows = []
        for r in refs:
            year = (r.meta or {}).get("year") or ""
            # Run titles through the JATS/entity cleanup before
            # excerpting — otherwise a title like
            # ``Cu/ZnO<sub>x</sub>`` lands in the list verbatim and
            # any LLM reading it copies the markup back into prose.
            # (MCP critic MINOR — list view leaks raw HTML/JATS.)
            preview = _excerpt(title_md(r.title), limit=80)
            rows.append(
                {
                    "handle": _pa(r),
                    "year": f"({year})" if year else "",
                    "preview": preview,
                }
            )
        lines.append(render_agent_table(rows, schema=["handle", "year", "preview"]))
        body = "\n".join(lines)
        body += render_next_section(
            [
                (
                    f"{render_verb('search', self.spec.kind, q='your topic')}",
                    "find a specific paper by topic",
                ),
                (
                    # ``'pa<id>'`` was an unresolvable placeholder — every
                    # row above already prints a real handle; interpolate
                    # the first one (same fix _paper_search.py's
                    # equivalent affordance already applies) so the
                    # advertised call actually executes.
                    f"{render_verb('get', None, id=str(_pa(refs[0])))}",
                    "open one paper from the list (paste any handle above)",
                ),
            ]
        )
        return Response(body=body)

    #: Queryless-browse sort keys → ``Store.list_refs`` ``order_by`` and the
    #: ``meta`` key a date sort annotates each row with. ``sort`` reaches
    #: this method only from kinds that accept it (cfp); paper's search
    #: never passes one.
    _BROWSE_SORTS: ClassVar[dict[str, tuple[str, str | None]]] = {
        "recency": ("updated_desc", None),
        "deadline": ("deadline_asc", "deadline"),
        "opens_on": ("opens_on_asc", "opens_on"),
    }

    def _render_tags_only_search(
        self,
        *,
        tags: list[str] | None,
        page: int,
        page_size: int,
        sort: str | None = None,
        ids: list[str] | None = None,
        include_ref_ids: list[int] | None = None,
        exclude_ref_ids: list[int] | None = None,
        exclude: list[str] | None = None,
        after: int | str | None = None,
        before: int | str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> Response:
        """Filter-only enumeration for ``search(kind=..., tags=[...])``.

        No q= means no lex/semantic ranking to fuse — this lists live
        refs matching the tag filter, most-recently-updated first, the
        same shape ``_numeric_ref.py``'s ``_list_by_tags`` gives the
        numeric-ref kinds. Kept separate from :meth:`_render_list_papers`
        (unfiltered) so the tag filter and its "N of TOTAL" count stay
        exact — this refs.count(*) doesn't share the unfiltered path's
        chunk-count callout, which isn't tag-scoped.

        The dispatch-injected id channels and the date bounds are
        honoured too (r2 S2 — a queryless listing must never drop a
        filter silently): ``include_ref_ids``/``exclude_ref_ids``
        (cited=/hubbed=/uncited=), ``ids=``, ``exclude=``, publish-year
        ``after=``/``before=`` and the ``since=``/``until=`` created
        window all intersect the listing with an honest total.

        ``sort`` names a :attr:`_BROWSE_SORTS` key; a date sort annotates
        each row with that ``meta`` date and a missing date reads
        ``(no <key>)`` (undated rows sort last). ``tags=None`` enumerates
        the whole kind — only reachable where the kind's own ``search``
        allows a bare browse (cfp).
        """
        kind = self.spec.kind
        normalized_tags = Tag.normalize_filter(tags, kind=kind)
        if ids is not None:
            wanted = resolve_exclude_paper_ids(
                [str(i) for i in ids], store=self.store, kind=kind
            )
            include_ref_ids = sorted(
                set(include_ref_ids) & wanted if include_ref_ids is not None else wanted
            )
        bf = self._resolve_browse_filters(
            include_ref_ids=include_ref_ids,
            exclude_ref_ids=exclude_ref_ids,
            exclude=exclude,
            after=after,
            before=before,
            since=since,
            until=until,
        )
        order_by, date_key = self._BROWSE_SORTS.get(
            sort or "recency", self._BROWSE_SORTS["recency"]
        )
        page_size = max(1, int(page_size))
        offset = max(0, (int(page) - 1) * page_size)
        filters: dict[str, Any] = {
            "include_ref_ids": bf["include_ref_ids"],
            "exclude_ref_ids": bf["exclude_ref_ids"],
            "year_from": bf["year_from"],
            "year_to": bf["year_to"],
            "created_after": bf["since"],
            "created_before": bf["until"],
            "exclude_tags": _junk_exclude(tags),
        }
        refs = self.store.list_refs(
            kind=kind,
            tags=normalized_tags,
            limit=page_size,
            offset=offset,
            order_by=order_by,
            **filters,
        )
        total = self.store.count_refs(kind=kind, tags=normalized_tags, **filters)
        if not refs:
            scope = f" tagged {list(tags or [])}" if normalized_tags else ""
            body = f"no {kind} entries{scope}"
            body += render_next_section(
                [
                    (
                        f"{render_verb('search', kind, q='your topic')}",
                        "drop the tag filter and search by topic instead",
                    ),
                ]
            )
            return Response(body=body)
        suffix = "" if total <= len(refs) and page == 1 else f" of {total}"
        tag_scope = f" tagged {list(tags or [])}" if normalized_tags else ""
        sort_scope = f" by {sort}" if sort and sort != "recency" else ""
        lines = [
            f"# {len(refs)} {kind}{'s' if len(refs) != 1 else ''}"
            f"{tag_scope}{sort_scope}{suffix}"
        ]
        lines.append(self._render_browse_rows(refs, date_key))
        body = "\n".join(lines)
        next_ops: list[tuple[str, str]] = []
        # The verb refuses ``page=`` (gr530420, gr634204): a "next page"
        # row would advertise a call that errors. Raising ``page_size``
        # is the one honest continuation; the doubling clamps at the
        # 100-row search cap (tools/core.py refuses above it), and at the
        # cap itself nothing is offered.
        if offset + len(refs) < total and page_size < 100:
            browse_args: dict[str, Any] = {}
            if ids is not None:
                browse_args["ids"] = ids
            if sort is not None:
                browse_args["sort"] = sort
            next_ops.append(
                (
                    # Echo the caller's tag spellings, not the
                    # normalized filter — ``~``/``=OPEN:`` emissions
                    # don't parse back, so replaying them refused the
                    # continuation outright (gr802627 review).
                    f"{
                        render_verb(
                            'search',
                            kind,
                            tags=list(tags) if tags else None,
                            page_size=min(100, page_size * 2),
                            args=browse_args,
                        )
                    }",
                    "see more entries (raise page_size)",
                )
            )
        next_ops.append(
            (
                f"{render_verb('get', None, id=str(_pa(refs[0])))}",
                f"open one {kind} from the list (paste any handle above)",
            )
        )
        body += render_next_section(next_ops)
        return Response(body=body)

    def _render_browse_rows(self, refs: list[Ref], date_key: str | None) -> str:
        ref_sizes = self.store.chunks.body_byte_counts([r.id for r in refs])
        rows = []
        for ref in refs:
            meta = ref.meta or {}
            if date_key:
                day = meta.get(date_key)
                when = f"{date_key} {day}" if day else f"(no {date_key})"
            else:
                year = meta.get("year")
                when = f"({year})" if year else ""
            rows.append(
                {
                    "handle": _pa(ref),
                    "when": when,
                    "preview": _excerpt(title_md(ref.title), limit=80),
                    "size": _size_cell(ref_sizes.get(ref.id, 0)),
                }
            )
        return render_agent_table(rows, schema=["handle", "when", "preview", "size"])


# ---------------------------------------------------------------------------
# Slug + chunk parsing
# ---------------------------------------------------------------------------

# Slugs are lowercase alphanumeric + hyphens. The `~` introduces a chunk
# selector; the rest of the string is parsed as a path of `view/sub`
# segments.
_SLUG_RE = re.compile(r"^([a-z0-9][a-z0-9\-]*)(.*)$")
#: Chunk-local span window on the resumable sentences read
#: (``slug~38/sentences/s40..80``): ``s40``, ``s40..80`` or the
#: open-ended ``s40..``. See :func:`_parse_sentence_window`.
_SENTENCE_WINDOW_RE = re.compile(r"s(\d+)(\.\.(\d*))?")

# The one DOI pattern lives in ``precis.store._identifiers_ops``
# (gr516333 — ``_paper_search`` imports it lazily from there). DOI-form
# ids can't be routed through ``_SLUG_RE`` — the suffix can legally
# contain slashes and dots, so the regex would try to split the DOI on
# ``/`` as a view path and fail. Chunk selectors (``~38``) still attach
# to DOI-form ids via the pattern's group 2; view paths (``/abstract``)
# do not — use the ``view=`` kwarg instead, because we can't safely
# disambiguate ``/abstract`` as "view=abstract" vs "DOI suffix
# /abstract".

_VIEW_PATH_ALIASES: dict[tuple[str, ...], str] = {
    ("cite", "bib"): "bibtex",
    ("cite", "bibtex"): "bibtex",
    ("cite", "ris"): "ris",
    ("cite", "endnote"): "endnote",
    ("abstract",): "abstract",
    ("toc",): "toc",
    ("figures",): "figures",
    # Chunk-scoped like ``toc``: ``slug~N/sentences`` is the path form of
    # ``get(id='slug~N', view='sentences')`` (gr716229). On a bare slug it
    # parses fine and the ref-level check refuses it with the
    # chunk-addressed call.
    ("sentences",): "sentences",
    ("summaries",): "summaries",
    ("bibtex",): "bibtex",
    ("ris",): "ris",
    ("endnote",): "endnote",
    # The gr725288 views take the path form too — the help advertises
    # ``slug/<view>`` as equivalent to ``view=``, and callers guessing
    # ``slug/refs`` earned a BadInput where the kwarg succeeded
    # (``references`` mirrors the kwarg alias).
    ("refs",): "refs",
    ("references",): "refs",
    ("si",): "si",
}


# ── Journal-template heading filter ────────────────────────────────
#
# The markdown ingester (marker / PDFs → markdown) sometimes promotes
# page chrome to H1 / H2: an article-type label like ``PAPER`` at the
# top of a journal page, ``View Article Online`` from the side nav,
# ``Broader context`` from a publisher sidebar, ``Article info``
# blocks. None of these are real paper sections. They mislead the
# TOC's H2-mode policy — typically one of them then expands to cover
# the entire body because the actual Introduction / Methods / Results
# aren't marked with markdown headings, and the agent ends up with a
# TOC labelled "Broader context" for 85 chunks of unrelated body.
#
# Filter is a small allow-deny: known template strings + an "all-caps
# short word" rule for the ``PAPER`` / ``ARTICLE`` / ``BRIEF`` class.
# Real sections are almost never single uppercase words, so the rule
# is conservative.

#: Case-insensitive exact-match strings that are journal-template
#: chrome, not real section headings. Extend as new patterns appear.
_JOURNAL_TEMPLATE_HEADINGS: frozenset[str] = frozenset(
    {
        # Article-type labels
        "paper",
        "article",
        "review",
        "review article",
        "research article",
        "editorial",
        "communication",
        "letter",
        "news",
        "perspective",
        "news & views",
        # Journal page nav / chrome
        "view article online",
        "article info",
        "article information",
        "article history",
        "article menu",
        "cite this article",
        "how to cite",
        "download pdf",
        "download citation",
        "metrics",
        "altmetric",
        "open access",
        # Date stamps that sometimes get heading-promoted
        "received",
        "accepted",
        "revised",
        "published",
        "published online",
        # Publisher sidebars
        "broader context",
        "graphical abstract",
        "highlights",
        "key points",
        # Footer chrome
        "permissions",
        "reprints",
        "supporting information",
        "supplementary information",
        "supplementary material",
        "this journal is",
    }
)


_RETRACTION_LABELS: dict[str, str] = {
    "retracted": "RETRACTED",
    "expression_of_concern": "EXPRESSION OF CONCERN",
    "corrected": "CORRECTED",
}


def _toc_readiness_line(store: Store, ref_id: int) -> str | None:
    """``readiness: embedded N/M · summarised N/M · keyworded N/M`` for
    ``get(kind='paper', view='toc')`` (read-for-question loop, slice 4 /
    docs/backlog/embed-status-hint-three-state.md) — lets a caller that
    just edited a paper's chunks poll "is my edit embedded/summarised
    yet" instead of guessing or re-searching blindly.

    ``None`` when the paper has no body chunks yet (nothing to report —
    :func:`~precis.utils.toc_db._empty_body` already says so). Body chunks
    only (``ord >= 0``). The three fractions have independent denominators —
    ``embedded``'s is :func:`~precis.workers.embed.eligible_chunk_count`
    (excludes ``EmbedHandler.skip_chunk_kinds`` + ``no_index``),
    ``summarised``'s is
    :func:`~precis.workers.llm_summarize.eligible_chunk_count` (excludes
    ``SKIP_KINDS``, the ``[MIN_CHUNK_CHARS, MAX_CHUNK_CHARS]`` window, and
    ``no_index``), ``keyworded``'s is
    :func:`~precis.workers.chunk_keywords.keyword_eligible_chunk_count`
    (``SKIP_KINDS``, the ``MIN_CHUNK_CHARS`` floor, ``no_index``) —
    each matches the predicate its own "not done" count
    uses, so a structurally-ineligible chunk (a ``table``, or a stub below
    ``MIN_CHUNK_CHARS``) never reads as silently "done" in a denominator it
    can't actually satisfy. ``· failed N`` is appended only when the
    scoped embed count reports a genuine failure
    (:func:`~precis.workers.embed.failed_embedding_count`) — most papers
    show none. A ``— keywords pending for N chunks`` tail names the
    still-NULL ``keywords`` backlog (gr520238 — the fraction alone reads
    as broken on a paper whose labels are sections while the
    ``chunk_keywords`` backlog drains). Counted entirely in SQL — no
    chunk rows are fetched here.
    """
    from precis.workers.chunk_keywords import (
        keyword_eligible_chunk_count,
        unkeyworded_chunk_count,
    )
    from precis.workers.embed import (
        eligible_chunk_count as eligible_embed_chunk_count,
    )
    from precis.workers.embed import failed_embedding_count, unembedded_chunk_count
    from precis.workers.llm_summarize import (
        eligible_chunk_count as eligible_summary_chunk_count,
    )
    from precis.workers.llm_summarize import unsummarized_chunk_count

    if store.chunks.count_chunks(ref_id) == 0:
        return None
    with store.pool.connection() as conn:
        eligible_embed = eligible_embed_chunk_count(conn, ref_id=ref_id)
        not_embedded = unembedded_chunk_count(conn, ref_id=ref_id)
        failed = failed_embedding_count(conn, ref_id=ref_id)
        eligible_summary = eligible_summary_chunk_count(conn, ref_id=ref_id)
        not_summarised = unsummarized_chunk_count(conn, ref_id=ref_id)
        eligible_keywords = keyword_eligible_chunk_count(conn, ref_id=ref_id)
        not_keyworded = unkeyworded_chunk_count(conn, ref_id=ref_id)
    from precis.bench import switches as bench_switches

    sw = bench_switches.current()
    embedded = eligible_embed - not_embedded
    summarised = eligible_summary - not_summarised
    keyworded = eligible_keywords - not_keyworded
    line = f"readiness: embedded {embedded}/{eligible_embed}"
    # Memory-ablation switches: an off layer is absent from the line.
    if sw.summary:
        line += f" · summarised {summarised}/{eligible_summary}"
    if sw.kwd:
        line += f" · keyworded {keyworded}/{eligible_keywords}"
    if failed:
        line += f" · failed {failed}"
    if not_keyworded and sw.kwd:
        line += (
            f" — keywords pending for {not_keyworded} chunks; "
            "labels appear as chunk_keywords drains"
        )
    return line


# A body this small whose last chunk stops mid-sentence is a held fragment
# (front matter + a few intro paragraphs), not a short paper (gr779217).
_FRAGMENT_MAX_BODY_CHARS = 12_000
_SENTENCE_END = (".", "!", "?", ":", ")", "]", '"', "\u201d", "'", "\u2019")


def _fragment_warning_for(total_chars: int, last_text: str) -> str | None:
    """Warning text when a body is tiny and its last chunk ends mid-sentence."""
    tail = last_text.rstrip()
    if total_chars >= _FRAGMENT_MAX_BODY_CHARS or not tail:
        return None
    if tail.endswith(_SENTENCE_END):
        return None
    return (
        f"> **Truncated body?** only {total_chars} chars held and the last "
        "chunk ends mid-sentence — this copy looks like front matter only "
        "(no results, methods or conclusions). Absent text here is not "
        "evidence about the literature; re-fetch the full text before "
        "reading or citing a negative."
    )


def _fragment_warning(store: Store, ref_id: int) -> str | None:
    """:func:`_fragment_warning_for` over the paper's live body chunks."""
    with store.pool.connection() as conn:
        total = conn.execute(
            "SELECT COALESCE(SUM(char_length(text)), 0) FROM chunks "
            "WHERE ref_id = %s AND ord >= 0 AND retired_at IS NULL",
            (ref_id,),
        ).fetchone()
        last = conn.execute(
            "SELECT text FROM chunks WHERE ref_id = %s AND ord >= 0 "
            "AND retired_at IS NULL ORDER BY ord DESC LIMIT 1",
            (ref_id,),
        ).fetchone()
    if not last or total is None:
        return None
    return _fragment_warning_for(int(total[0]), last[0] or "")


def _retraction_banner(ref: Ref) -> str | None:
    """One-line warning banner for retracted / EoC / corrected papers.

    Returns ``None`` when ``ref.retraction_status`` is unset. Otherwise
    returns a single Markdown line including the status label, a date
    when ``retracted_at`` is populated, and a pointer to the provenance
    handler for full notice details. The banner is meant to be the
    first line of any paper view (overview / TOC / chunks).
    """
    status = (ref.retraction_status or "").strip().lower()
    if not status:
        return None
    label = _RETRACTION_LABELS.get(status, status.upper())
    parts = [f"> [!] **{label}**"]
    when = ref.retracted_at
    if when is not None:
        parts.append(f"({when.date().isoformat()})")
    reason = (ref.retraction_reason or "").strip()
    if reason:
        parts.append(f"— {_clean_inline_text(reason)}")
    doi = (ref.meta or {}).get("doi") if ref.meta else None
    if doi:
        parts.append(
            f"— see `{render_verb('get', 'provenance', id=str(doi))}` for the full notice."
        )
    else:
        parts.append("— see the provenance handler for the full notice.")
    return " ".join(parts)


def _glyph_damage_banner(caveat: str) -> str:
    return f"> [!] **GLYPH-DAMAGED SOURCE** — {caveat}"


def _render_correction_record(c: ChunkCorrection) -> str:
    """One correction record as a ``> [✓]`` line plus optional note line —
    rendered under the passage it covers on chunk reads and listed by
    ``view='corrections'`` (gr724751)."""
    tier_label = {
        "human-read": "human-read",
        "inferred": "inferred from context",
        "confirmed-misprint": "confirmed as printed; source misprint",
    }.get(c.tier, c.tier)
    line = f"> [✓] CORRECTED ({tier_label}): {c.extracted_span!r} reads {c.corrected_span!r}"
    detail: list[str] = []
    if c.reader:
        detail.append(f"read by {c.reader}")
    if c.source_file:
        src = c.source_file
        if c.page is not None:
            src = f"{src} p. {c.page}"
        detail.append(f"from {src}")
    if c.approved_by:
        detail.append(f"approved by {c.approved_by}")
    if c.created_by:
        detail.append(f"recorded by {c.created_by}")
    detail.append(str(c.created_at.date().isoformat()))
    line += " — " + ", ".join(detail)
    if c.note:
        line += f"\n> {c.note}"
    return line


def _passage_glyph_warning(
    block: ChunkRow,
    has_glyph_caveat: bool,
    corrections: tuple[ChunkCorrection, ...] = (),
) -> list[str]:
    """The damage banner, rendered ABOVE the passage; suppressed where
    correction records cover every signature. The records themselves
    render beneath the text (:func:`_passage_correction_lines`)."""
    if block.ord >= 0 and not has_glyph_caveat:
        caveat = passage_glyph_caveat(
            block.text, [c.extracted_span for c in corrections]
        )
        if caveat:
            return [_glyph_damage_banner(caveat), ""]
    return []


def _passage_correction_lines(corrections: tuple[ChunkCorrection, ...]) -> list[str]:
    """One line per correction record covering a passage — rendered
    UNDER the passage text, even when the passage shows no generic damage
    signature, so a confirmed reading sits next to the damaged text."""
    return [_render_correction_record(c) for c in corrections]


def _paper_banner(ref: Ref, *, store: Store | None = None) -> str | None:
    """Combined banner block for the top of a paper view: the retraction
    banner, then (when ``meta.glyph_health`` is suspected) a glyph-damage
    line in the same ``> [!]`` style, then a one-page-PDF coverage line
    (gr372863). ``None`` when none applies.

    The one-page line corroborates via :meth:`Store.is_one_page_preview`
    when a store is passed — the numbered-page span alone is not enough:
    the physical page count and the body volume must also say "preview"
    (gr514187). Without a store it falls back to the raw span check."""
    from precis.handlers._paper_tables import refinement_warning

    lines = [_retraction_banner(ref), refinement_warning(ref)]
    caveat = glyph_caveat(ref.meta)
    if caveat:
        lines.append(_glyph_damage_banner(caveat))
    one_page = (
        store.is_one_page_preview(ref) if store is not None else ref.is_one_page_pdf
    )
    if one_page:
        lines.append(f"> [!] **{ONE_PAGE_COVERAGE_NOTE}**")
    out = [ln for ln in lines if ln]
    return "\n".join(out) if out else None


def _venue_metrics_line(vm: VenueMetrics) -> str:
    """The one-line venue-metrics read on the paper overview (gr606422):
    ``venue metrics: SJR 2.71 · Q1 (SJR 2024) · OA 2yr-mean-cited 11.4 ·
    OA h-index 244`` — only the feeds that actually reported."""
    bits: list[str] = []
    if vm.sjr is not None:
        bits.append(f"SJR {vm.sjr:.3g}")
    if vm.sjr_quartile:
        vintage = f" {vm.sjr_year}" if vm.sjr_year else ""
        bits.append(f"{vm.sjr_quartile} (SJR{vintage})")
    if vm.openalex_2yr_mean_citedness is not None:
        bits.append(f"OA 2yr-mean-cited {vm.openalex_2yr_mean_citedness:.3g}")
    if vm.openalex_h_index is not None:
        bits.append(f"OA h-index {vm.openalex_h_index}")
    return "venue metrics: " + " · ".join(bits)


def _is_journal_template_heading(title: str) -> bool:
    """True when ``title`` is journal-template chrome, not a real section.

    Three rules, in order:

    1. Exact (case-insensitive) match against
       :data:`_JOURNAL_TEMPLATE_HEADINGS` — known offenders from the
       major chemistry / biology / physics publishers.
    2. Single uppercase word ≤ 8 chars (``PAPER``, ``ARTICLE``,
       ``NEWS``, ``BRIEF``). Real H1/H2 section titles are almost
       never a single short ALL-CAPS word; when they are, the cost
       of dropping one real section beats the cost of admitting
       the chrome.
    3. Empty / whitespace-only.

    Otherwise pass through.
    """
    if not title or not title.strip():
        return True
    raw = title.strip()
    if raw.lower() in _JOURNAL_TEMPLATE_HEADINGS:
        return True
    if raw.isupper() and raw.isalpha() and " " not in raw and 2 <= len(raw) <= 8:
        return True
    return False


def _existing_paper_authors_hint(ref_id: int, authors: list[dict[str, Any]]) -> str:
    return (
        "(supplied authors not applied to the existing paper; "
        f"{render_verb('edit', 'paper', id=f'pa{ref_id}', authors=authors)} "
        "to change its byline)"
    )


def _render_tracked_paper(ref: Ref) -> str:
    held = getattr(ref, "pdf_sha256", None) is not None
    where = "held" if held else "stub (awaiting fetch)"
    handle = _pa(ref)
    title = title_md((ref.title or "").split("\n", 1)[0].strip())
    line = f"\n→ {where}: {handle}"
    if title and title.lower() != "paper":
        line += f" — {title[:120]}"
    return line + f"\n  {render_verb('get', None, id=str(handle))} to read it"


def _render_citation_candidates(citation: str, cands: list[dict[str, Any]]) -> str:
    """Candidate list for a citation string that did not resolve to exactly
    one full-confidence DOI. Nothing was minted.

    Zero-confidence candidates are noise, not picks (gr799897): when
    every Crossref hit matched none of the parsed locator the answer is
    "no match" plus the rungs that can still find the paper — the held
    corpus by title, then Semantic Scholar for the DOI — never a
    "Pick one" list of unrelated records.
    """
    if all(c["confidence"] <= 0.0 for c in cands):
        if cands:
            summary = (
                f"No match for citation {citation!r}; nothing minted. "
                f"All {len(cands)} Crossref candidates scored conf=0.00."
            )
        else:
            summary = f"No Crossref match for citation {citation!r}; nothing minted."
        return summary + render_next_section(
            [
                (
                    'search {"t": "paper", "title": "<title>"}',
                    "the paper may already be held",
                ),
                (
                    'search {"t": "semanticscholar", "q": "<title>"}',
                    'find the DOI, then create {"path": "paper/put", "doi": "<doi>"}',
                ),
            ]
        )
    lines = [
        f"No single confident match for citation {citation!r}; nothing "
        "minted. Candidates (confidence 0-1):"
    ]
    for c in cands:
        lines.append(
            f"- doi:{c['doi']}  conf={c['confidence']:.2f}  "
            f"{c['first_author'] or '?'} {c['year'] or '?'} — "
            f"{c['journal']} {c['volume'] or ''} {c['page'] or ''} — "
            f"{c['title']}"
        )
    lines.append(
        f"Pick one: {render_verb('put', 'paper', doi=str(cands[0]['doi']))}  "
        "(substitute the right DOI)"
    )
    return "\n".join(lines)


def resolve_paper_slug(
    store: Store, id: str | int, *, kind: str = "paper"
) -> tuple[str, int]:
    """Coerce a paper id to a ``(canonical slug, ref_id)`` pair — the module-level home
    of what ``PaperHandler._resolve_paper_slug`` used to do inline, shared
    with ``precis paper fetch-si``.

    Accepts a numeric ``ref_id`` (the web addresses papers by id, e.g. the
    triage queue's "Clear flag" → ``tag`` and the detail page's link ops),
    a slug, or a DOI/identifier form. Slugs are never all-digits, so the
    numeric branch is unambiguous — and it must come first, because
    :func:`resolve_live_slug_ref` stringifies its id and would otherwise
    look ``"5822"`` up as a *cite_key* (a guaranteed miss that raised
    ``NotFound`` and silently no-op'd the web tag ops).

    Rejects chunk selectors and path views — link/tag ops live at the ref
    level only. Raises ``BadInput`` (selector present) or ``NotFound``
    (slug unknown) so the caller can let those propagate.
    """
    if isinstance(id, int) or (isinstance(id, str) and id.strip().isdigit()):
        ref_id = int(id)
        ref = store.fetch_refs_by_ids([ref_id], include_deleted=False).get(ref_id)
        if ref is None or ref.kind != kind:
            raise NotFound(
                f"{kind} id={ref_id} not found",
                next=f"{render_verb('search', kind, q='...')} to find existing",
            )
        return ref.slug or str(ref_id), ref_id
    raw_id = _maybe_resolve_doi(store, str(id), kind=kind)
    slug, chunk_spec, path_view, _s_win = _parse_paper_id(raw_id, kind)
    reject_chunk_or_path_view(
        kind=kind,
        slug=slug,
        sel=chunk_spec,
        path_view=path_view,
    )
    ref = resolve_live_slug_ref(
        store,
        kind=kind,
        id=slug,
        next_hint=(f"{render_verb('search', kind, q='...')} to find existing slugs"),
        options=lambda: _suggest_paper_slugs(slug, store=store, kind=kind),
    )
    return ref.slug or str(ref.id), ref.id


def _maybe_resolve_doi(store: Store, raw: str, *, kind: str = "paper") -> str:
    """Translate an identifier-form paper id to its slug form.

    When an agent hands us a paper identifier — a DOI
    (``10.1111/jnc.13915``, or the ``doi:``/``doi.org`` URL spellings
    callers actually paste), an arXiv id (``2401.00001``,
    ``cs.LG/0501001``, ``arxiv:``-prefixed), or any other scheme
    :func:`detect_identifier_scheme` recognises (S2 sha1, PubMed,
    OpenAlex…) — route it through ``ref_identifiers`` and substitute
    the slug so the rest of the pipeline (``_parse_paper_id``,
    :func:`resolve_live_slug_ref`, rendering) stays slug-addressed
    and unchanged (gr484234: only the bare ``10.`` shape used to
    resolve; every other accepted spelling fell through to "illegal
    character" or a misleading slug NotFound).

    Chunk selectors ride along: ``10.1111/jnc.13915~38`` →
    ``wang2020dopamine~38``. View paths are *not* supported on
    identifier-form ids — DOI suffixes can legally contain ``/``, so we
    can't disambiguate ``10.1000/foo/abstract`` between "DOI
    literal" and "DOI + view=abstract". The caller must use the
    ``view=`` kwarg alongside an identifier-form id.

    Non-identifier inputs are returned unchanged — this function is a
    no-op on slug-form ids. Bare digits (``_PUBMED_RE``-shaped) that
    resolve to nothing also pass through, so the slug resolver's
    digits→ref_id fallback keeps working.

    ``kind`` is the requested kind — ``cfp``/``datasheet`` inherit this
    resolution — and only scopes the search fallback at the end of the
    miss hint: a ``read:<kind>`` capability token cannot run
    ``search(kind='paper')`` (gr790191 review). The mint offers stay
    paper-shaped regardless — a DOI names a paper, and neither sibling
    kind's ``put`` takes an identifier.

    Raises :class:`NotFound` when the identifier is well-formed but no
    live paper carries it; the error carries an acquire hint rather
    than falling through to the generic illegal-character error. The
    hint is mint-led here: this resolver also serves ``scope=`` /
    ``exclude=`` resolution and the edit doors, where a queueing get is
    not the call being retried — the get path queues the bounded ingest
    itself (:func:`_queue_doi_ingest`, gr819220).
    """
    base, sep, sel = raw.partition("~")
    if not base:
        return raw
    scheme = detect_identifier_scheme(base)
    if scheme is None:
        return raw
    slug = store.find_paper_slug_by_identifier(base)
    if slug is None and scheme == "arxiv":
        # A DataCite DOI can resolve through an arXiv alias, but DOI
        # ingest also creates stubs that carry only the DOI.
        doi = _queueable_doi(base)
        if doi is not None:
            slug = store.find_paper_slug_by_identifier(f"doi:{doi}")
            scheme = "doi"
    if slug is None and base.isdigit():
        # Pure digits are also the digits→ref_id fallback the slug
        # resolver admonishes (resolve_live_slug_ref's A1 branch) —
        # leave them there rather than report an unheld PubMed id.
        return raw
    if slug is None:
        ident = base
        if scheme == "doi":
            from precis.identity import normalize_doi

            ident = normalize_doi(base) or base
        mint = {
            "doi": f"{render_verb('put', 'paper', doi=ident)}",
            "arxiv": f"{render_verb('put', 'paper', arxiv=str(ident))}",
            "s2": f"{render_verb('put', 'paper', identifier=f's2:{ident}')}",
            "pubmed": f"{render_verb('put', 'paper', identifier=f'pubmed:{ident}')}",
        }.get(
            scheme,
            'create {"path": "paper/put", "title": "<title>"}',
        )
        # Keep each action separate so a caller that may not write can
        # retain the search when the acquisition calls drop. Each write
        # call is gated at build on the caller's ``put`` permission
        # (:func:`_kind_write_permitted`, gr790191 review):
        # ``render_error``'s scope filter only knows the process verdict,
        # so a capability token without ``write:<kind>`` would otherwise
        # read a recipe its allow-list refuses. ``{ident!r}`` (not a
        # bare ``'{ident}'``): a DOI suffix can legally carry an
        # apostrophe, and repr quoting is the only spelling that still
        # parses there.
        nxt = []
        if _kind_write_permitted("paper"):
            nxt.append(mint)
        if _kind_write_permitted("finding"):
            nxt.append(
                f"{
                    render_verb(
                        'put',
                        'finding',
                        title='<short claim>',
                        body='<claim>',
                        wants=[{scheme: ident}],
                        provenance='<chunk you read the claim in>',
                    )
                }"
            )
        # The search offer names the requested kind, not always paper:
        # a ``read:cfp`` / ``read:datasheet`` token cannot run a paper
        # search, and every caller wants the corpus it asked for
        # (gr790191 review).
        nxt.append(f"{render_verb('search', kind, q='<title>')}")
        raise NotFound(
            f"paper with {scheme.upper()} {base!r} not ingested",
            next=nxt,
        )
    return slug + ("~" + sel if sel else "")


def _queueable_doi(raw: str) -> str | None:
    """Return the canonical DOI from a get id, including an arXiv
    DataCite DOI detected as arXiv. Return ``None`` for other identifier
    shapes so the caller retains its normal NotFound/BadInput path."""
    base, _, _sel = raw.partition("~")
    if detect_identifier_scheme(base) not in ("doi", "arxiv"):
        return None
    from precis.identity import normalize_doi

    doi = normalize_doi(base)
    if doi is None or _DOI_RE.match(doi) is None:
        return None
    return doi


def _kind_write_permitted(kind: str) -> bool:
    """The caller's effective ``put`` permission on ``kind``.

    ``current_scope()`` is the process verdict (read-only serve, deny
    envelope, boot probe). A bound ``_KIND_GATE`` is the per-request
    one — the capability token's allow-list (gr595554): a ``read`` /
    ``read:<kind>`` bearer reaches the kind's get on a writable serve,
    and ``get`` with ``args={'queue': …}`` still classifies as a read
    call to ``_capability_refusal``, so the resubmit hints and the job
    mint they perform must re-judge the write (gr790191 review).
    The other caller classes need no probe of their own: a PAT, a
    scoped-OAuth app and a slice grant are refused at dispatch before
    the get (``_personal_call_allowed``'s private-kind/allow-list
    and the grant's ``refusal``), while the ``mcp:full`` OAuth caller
    that check does admit gets ``put`` from the same verbs test — and
    binds no gate, a capability stamp never being a personal principal.
    The two probes are still the whole answer.
    """
    from precis.runtime.scope import current_scope

    if current_scope() == "read":
        return False
    from precis.runtime.dispatch import _KIND_GATE

    gate = _KIND_GATE.get()
    if gate is None:
        return True
    try:
        gate("put", {"kind": kind})
    except Denied:
        return False
    return True


def _paper_write_permitted() -> bool:
    """The caller's effective ``put(kind='paper')`` permission —
    :func:`_kind_write_permitted` on the paper kind."""
    return _kind_write_permitted("paper")


def _kind_read_permitted(kind: str) -> bool:
    """The caller's effective ``get`` permission on ``kind``.

    ``get`` is a read verb, so a read-only process scope never refuses
    it — the only bound that can is a capability token's allow-list
    (``_KIND_GATE``): a ``write:paper`` token queues the ingest job the
    DOI miss names but is refused ``get(kind='job')``, so an ack's link
    to another kind is only worth rendering when this probe passes
    (gr790191 review)."""
    from precis.runtime.dispatch import _KIND_GATE

    gate = _KIND_GATE.get()
    if gate is None:
        return True
    try:
        gate("get", {"kind": kind})
    except Denied:
        return False
    return True


def _paper_job_follow_up(job_id: int | None) -> str:
    """Gate the job link on job read permission (gr816119)."""
    if job_id is not None and _kind_read_permitted("job"):
        return f"Watch: {render_verb('get', 'job', id=job_id)}."
    return "Retry the paper read in a few minutes."


def _viewed_doi_not_held(raw: str, *, view: Any, kind: str) -> Response | None:
    """The viewed-get answer for an unheld paper DOI (gr819220).

    ``view='lookup'`` already answers an existence probe with a
    non-error "not held"; every other view earns the same treatment —
    a viewed get is a read of stored data, and on an unheld DOI "not
    held" IS the read answer (the mint door stays view-less so nothing
    queues, gr715493/gr717456). Rendering it as data instead of
    ``[error:NotFound]`` ends the retry-to-success loop the gripe
    counted: callers either retried the identical read or routed
    around it to an outside tool. The ``Next:`` section names the
    doors the caller may run — for a ``put``-permitted caller the
    viewless get that queues the bounded ingest and the direct mint;
    for everyone else the read-side search fallback. A non-DOI id or a
    non-paper kind returns ``None`` so the caller keeps the resolver's
    NotFound — a ``paper_ingest`` stub can never satisfy a
    ``cfp``/``datasheet`` read."""
    if view is None or kind != "paper":
        return None
    doi = _queueable_doi(raw)
    if doi is None:
        return None
    if _paper_write_permitted():
        offers = [
            (
                f"{render_verb('get', 'paper', id=doi)}",
                "queue a bounded ingest, then retry this read",
            ),
            (f"{render_verb('put', 'paper', doi=doi)}", "mint the stub directly"),
        ]
    else:
        offers = [
            (
                f"{render_verb('search', kind, q='<title>')}",
                "find an edition already held",
            )
        ]
    return Response(
        body=(
            f"{raw}: not held — a view get is a read of stored data, "
            "so it mints nothing" + render_next_section(offers)
        ),
        result_count=0,
    )


def _retired_paper_id_for_doi(store: Store, doi: str) -> int | None:
    """A retired paper ref still carrying this DOI in
    ``ref_identifiers``, else ``None``.

    ``retire_ref`` sets ``retired_at`` only — the alias row survives on
    the tombstone, so the DOI resolves nowhere under
    ``_maybe_resolve_doi``'s live-only lookup and lands here; the same
    (id_kind, id_value) join the retire door uses says whether the miss
    is a tombstone rather than a never-held DOI."""
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT pi.ref_id FROM ref_identifiers pi "
            "JOIN refs r ON r.ref_id = pi.ref_id "
            "WHERE pi.id_kind = 'doi' AND pi.id_value = %s "
            "AND r.kind = 'paper' AND r.retired_at IS NOT NULL LIMIT 1",
            (doi,),
        ).fetchone()
    return int(row[0]) if row else None


def _batch_paper_miss(raw: str, *, kind: str = "paper") -> str:
    doi = _queueable_doi(raw)
    if doi is None:
        return f"{raw}  not found"
    if not _paper_write_permitted():
        # The batch line is body text, out of ``render_error``'s reach —
        # a caller that may not write a paper (read scope, or a
        # capability token without ``write:paper``) gets the read-side
        # door instead of a refused recipe (gr790191 review). The
        # search names the requested kind — a ``read:cfp`` /
        # ``read:datasheet`` token cannot run a paper search.
        return f"{raw}  not ingested — {render_verb('search', kind, q='<title>')}"
    if kind == "paper":
        # The viewless get itself queues the ingest (gr819220) — the
        # cheapest door is the retry the caller was already making.
        return (
            f"{raw}  not ingested — request with a viewless "
            f"{render_verb('get', 'paper', id=doi)} or "
            f"{render_verb('put', 'paper', doi=doi)}"
        )
    # cfp/datasheet: a paper_ingest stub never satisfies their read —
    # keep the direct mint offer the resolver's hint also leads with.
    return f"{raw}  not ingested — request with {render_verb('put', 'paper', doi=doi)}"


def _queue_explicit(args: dict[str, Any] | None) -> bool:
    """``args={'queue': 'explicit'}`` — the deliberate resubmit past the
    daily get-queue cap (gr740575): the capped answer names the
    spelling, and the mint it allows rides the same unbounded-explicit
    lane ``put(kind='paper', doi=…)`` does, so it is neither counted
    toward nor refused by the ``discovered_via='get'`` cap. A bare
    ``queue=True`` reads as the same intent."""
    return _queue_explicit_value((args or {}).get("queue"))


def _queue_explicit_value(val: Any) -> bool:
    """The raw ``args['queue']`` value → the explicit lane (gr740575).

    ``find_in_ref`` takes the value forwarded by the dispatcher rather
    than the ``args`` dict itself, so the parse lives one level down."""
    if val is True:
        return True
    return isinstance(val, str) and val.strip().lower() == "explicit"


def _queue_doi_ingest(
    store: Store,
    raw: str,
    *,
    budget: list[int] | None = None,
    queue: bool,
    explicit: bool = False,
) -> Response | None:
    """Queue acquisition on a viewless paper get's DOI miss (gr819220).

    Restores the gr551840 ruling the opt-in (td770084) rolled back: a
    well-formed DOI nobody holds earns an ingest job, not a repeated
    "not ingested" — the gripe showed the opt-in spelling kept callers
    on an identical-retry loop or routed them to outside tools.

    Returns the ack for a queueable DOI id, including an arXiv
    DataCite DOI. Other identifier shapes return ``None`` and follow
    the caller's normal NotFound/BadInput path. No network, no fetch, no
    resolver call here: minting the ``paper_ingest`` row is the whole
    call — the worker's dispatch verifies the DOI and the ``fetch_oa``
    pass pulls the paper. The job's ``paper_ingest:<canonical doi>``
    idem key dedupes the retry loop, and a job that ended inside the
    retry window reports its failure instead of requeueing.

    Refusals that stay non-error acks (the review's bounds on the mint):
    a DOI whose only carrier is a retired ref answers the tombstone
    hint (re-ingesting a deleted paper is not the get's call); the
    fleet-wide daily cap and the per-batch cap answer with retry
    instructions. ``explicit``
    (gr740575 — the capped get's ``args={'queue': 'explicit'}``
    resubmit) lifts the daily cap only: the mint lands stamped
    ``discovered_via='get-explicit'``, so the deliberate ask stays
    unbounded like ``put`` while the implicit lane keeps its bound.
    ``budget``
    carries the batch caller's remaining mint allowance — a one-element
    list so the decrement survives the batch loop; a fresh mint
    (``state == 'queued'``) spends one, reuse/blocked/capped outcomes
    spend nothing. ``None`` also when the caller may not write
    ``paper`` (:func:`_paper_write_permitted` — read-only scope, or a
    capability token whose allow-list lacks ``write:paper``: the mint
    still classifies as a ``get`` to ``_capability_refusal``, so it is
    re-judged as the write it is — gr790191 review) or when
    a mint raises the read-only / privilege errors — ``get`` is in
    ``READ_ONLY_VERBS``, so on a read-only serve or a read-only DB role
    the caller's original NotFound with the acquire hint is the honest
    answer.

    ``queue=False`` marks a call that may not mint — a get naming a
    view (a read of stored data, gr715493) or a non-paper kind whose
    read a ``paper_ingest`` stub can never satisfy. The tombstone
    answer still renders; everything else returns ``None`` so the
    caller reports its own miss (:func:`_viewed_doi_not_held` for a
    viewed paper get, else the resolver's NotFound).

    The queued/reused/blocked acks name the job (``jo<id>`` receipt)
    and a ``get(kind='job', …)`` link, but the link renders only when
    the caller can read the job kind (:func:`_kind_read_permitted` —
    a ``write:paper`` capability token queues the mint its scope
    covers yet is refused ``get(kind='job')``; advertising it loops a
    dead call, gr790191 review). The receipt and the ``retry get``
    guidance stay either way.
    """
    doi = _queueable_doi(raw)
    if doi is None:
        return None
    tomb = _retired_paper_id_for_doi(store, doi)
    if tomb is not None:
        return Response(
            body=(
                f"paper with DOI {doi!r} resolves only to a deleted "
                f"paper (pa{tomb}, soft-deleted) — not queueing an "
                "ingest"
                + render_next_section(
                    [
                        (
                            f"{render_verb('get', 'paper', id=f'pa{tomb}', view='retired')}",
                            "read the tombstone",
                        )
                    ]
                )
            )
        )
    if not queue:
        return None
    if not _paper_write_permitted():
        return None
    if budget is not None and budget[0] <= 0:
        return Response(
            body=(
                f"paper with DOI {doi!r} not ingested; batch get-queue "
                f"cap reached ({_BATCH_DOI_QUEUE_CAP} per call) — "
                f"retry capped IDs in batches of at most {_BATCH_DOI_QUEUE_CAP}"
            )
        )
    from precis.workers.job_types import paper_ingest

    try:
        outcome = paper_ingest.ensure_queued(store, doi, explicit=explicit)
    except (
        psycopg.errors.ReadOnlySqlTransaction,
        psycopg.errors.InsufficientPrivilege,
    ):
        return None
    if outcome.state == "capped":
        return Response(
            body=(
                f"paper with DOI {doi!r} not ingested; daily get-queue "
                'cap reached — resubmit with "queue": "explicit" '
                "to queue it anyway, or "
                f"{render_verb('put', 'paper', doi=doi)} to mint the stub directly"
            )
        )
    if outcome.state == "blocked":
        detail = f" ({outcome.error})" if outcome.error else ""
        # The job link is only rendered when the caller can read the
        # job kind — ``write:paper`` alone does not grant it (gr790191
        # review). The jo<id> receipt and the retry guidance stay.
        job_section = (
            render_next_section(
                [
                    (
                        f"{render_verb('get', 'job', id=outcome.job_id)}",
                        "see the failed ingest attempt",
                    )
                ]
            )
            if _kind_read_permitted("job")
            else ""
        )
        return Response(
            body=(
                f"paper with DOI {doi!r} not ingested; the last ingest "
                f"attempt ended STATUS:{outcome.status} at "
                f"{outcome.finished_at}{detail} — not requeueing inside "
                f"the {paper_ingest.REQUEUE_WINDOW_HOURS}h window "
                f"(that was jo{outcome.job_id}); retry get later" + job_section
            ),
            ref_id=outcome.job_id,
        )
    if outcome.state == "queued" and budget is not None:
        budget[0] -= 1
    if outcome.state == "reused":
        head = (
            f"not ingested yet; ingest job jo{outcome.job_id} for {doi} "
            "is already queued/running"
        )
    else:
        head = f"not ingested yet; queued ingest job jo{outcome.job_id} for {doi}"
    job_section = (
        render_next_section(
            [
                (
                    f"{render_verb('get', 'job', id=outcome.job_id)}",
                    "check the ingest job",
                )
            ]
        )
        if _kind_read_permitted("job")
        else ""
    )
    return Response(
        body=(head + "; retry get in a few minutes" + job_section),
        ref_id=outcome.job_id,
        reused=(outcome.state == "reused"),
    )


def _supersede_chain_reaches(
    conn: Any, start_ref_id: int, needle_ref_id: int, *, cap: int = 8
) -> bool:
    """Walk raw ``meta.superseded_by`` pointers from ``start_ref_id``;
    True when the chain hits ``needle_ref_id`` within ``cap`` hops.

    Unlike :meth:`Store.follow_supersede` this ignores liveness — a
    live ref still carrying a merge stamp counts, because pointing a
    redirect at it would write a pointer cycle the reader-side follow
    would then spin on (its seen-set would return ``None``: a silent
    dead handle).
    """
    seen: set[int] = set()
    cur = start_ref_id
    for _ in range(cap):
        if cur == needle_ref_id:
            return True
        if cur in seen:
            return False
        seen.add(cur)
        row = conn.execute(
            "SELECT meta->>'superseded_by' FROM refs WHERE ref_id = %s",
            (cur,),
        ).fetchone()
        if row is None or row[0] is None:
            return False
        try:
            cur = int(row[0])
        except (TypeError, ValueError):
            return False
    return False


def _args_truthy(value: Any) -> bool:
    """``args={'retire': …}`` flag decode — ``'true'``/``'1'``/``'yes'``
    strings count as True, everything else (incl. ``'false'``) False.
    Mirrors :func:`precis.handlers._comment_timeline._truthy`."""
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return bool(value)


#: Inbound link relations that make a paper *cited-depended-on* — a live
#: ``cites``/``cited-by`` edge or a finding's ``awaits-evidence`` claim on
#: the stub. ``supersedes`` is handled separately (its src is by
#: construction retired, so a liveness filter would silence it).
_RETIRE_BLOCKING_RELATIONS = ("cites", "cited-by", "awaits-evidence")


def _retire_blockers(conn: Any, ref: Ref) -> list[str]:
    """Reasons ``ref`` may not be retired by the phantom-stub door
    (:meth:`PaperHandler._retire_stub`), as human strings; ``[]`` clears it.

    A phantom stub is title-only: no body chunks, no attached PDF, no
    external identifier (``ref_identifiers`` rows other than the
    ``cite_key`` — the slug is the internal id, not an external one), and
    nothing citing it: no live inbound cite edges, no ``[pa<id>]`` /
    ``§<cite_key>`` token in a live draft chunk (draft-scoped like the
    ``[fi<id>]`` delete guard — a token elsewhere is a mention, not a
    cite), no bib entry held on it, and no merge tombstone redirecting
    through it — the merge-survivor case, where each tombstone's
    redirect has to be moved to another survivor (``redirect_to``)
    before this ref can go.
    """
    blockers: list[str] = []
    row = conn.execute(
        "SELECT count(*) FROM chunks WHERE ref_id = %s "
        "AND retired_at IS NULL AND ord >= 0",
        (ref.id,),
    ).fetchone()
    if row and row[0]:
        blockers.append(f"{row[0]} live body chunk(s)")
    if ref.pdf_sha256:
        blockers.append("an attached PDF (pdf_sha256 is set)")
    ids = conn.execute(
        "SELECT id_kind, id_value FROM ref_identifiers "
        "WHERE ref_id = %s AND id_kind <> 'cite_key' ORDER BY id_kind",
        (ref.id,),
    ).fetchall()
    if ids:
        blockers.append(
            "external identifier(s): " + ", ".join(f"{k}:{v}" for k, v in ids)
        )
    citers = conn.execute(
        "SELECT s.kind, s.ref_id, x.relation "
        "FROM links x JOIN refs s ON s.ref_id = x.src_ref_id "
        "WHERE x.dst_ref_id = %s AND x.relation = ANY(%s) "
        "AND s.retired_at IS NULL",
        (ref.id, list(_RETIRE_BLOCKING_RELATIONS)),
    ).fetchall()
    # The survivor side of a merge: ``this -supersedes-> tombstone``
    # edges plus retired rows whose meta.superseded_by names this ref —
    # both spell "a redirect ends here". Retiring the survivor strands
    # each tombstone's resolution, so they must be moved (redirect_to on
    # the tombstone) first.
    victims = conn.execute(
        "SELECT d.kind, d.ref_id "
        "FROM links x JOIN refs d ON d.ref_id = x.dst_ref_id "
        "WHERE x.src_ref_id = %s AND x.relation = 'supersedes' "
        "AND d.retired_at IS NOT NULL",
        (ref.id,),
    ).fetchall()
    stamped = conn.execute(
        "SELECT kind, ref_id FROM refs WHERE retired_at IS NOT NULL "
        "AND meta->>'superseded_by' = %s",
        (str(ref.id),),
    ).fetchall()
    redirect_ends = {(k, i) for k, i in victims} | {(k, i) for k, i in stamped}
    if redirect_ends:
        blockers.append(
            "merge tombstone(s) redirect here: "
            + ", ".join(
                sorted(
                    handle_registry.try_format(k, i) or f"{k}{i}"
                    for k, i in redirect_ends
                )
            )
            + " — move each redirect to another survivor first "
            '(create {"path": "paper/edit", "id": "<pa<M>>", "redirect_to": "<other pa<M>>"} on the tombstone)'
        )
    if citers:
        blockers.append(
            "live inbound cite edge(s): "
            + ", ".join(
                f"{handle_registry.try_format(k, i) or f'{k}{i}'}:{rel}"
                for k, i, rel in citers
            )
        )
    cited_rows = conn.execute(
        "SELECT c.chunk_id, c.ref_id, r.kind "
        "FROM chunks c JOIN refs r ON r.ref_id = c.ref_id "
        "WHERE c.retired_at IS NULL AND c.ord >= 0 AND r.retired_at IS NULL "
        "AND r.kind = 'draft' AND c.ref_id <> %s AND c.text ~ %s "
        "ORDER BY c.ref_id, c.chunk_id LIMIT 10",
        (ref.id, _retire_cite_pattern(conn, ref)),
    ).fetchall()
    if cited_rows:
        docs = sorted({int(r[1]) for r in cited_rows})
        blockers.append(
            f"cited by token in {len(cited_rows)} live draft chunk(s) "
            f"across {len(docs)} draft(s)"
        )
    row = conn.execute(
        "SELECT count(*) FROM paper_bib_entries WHERE held_ref_id = %s",
        (ref.id,),
    ).fetchone()
    if row and row[0]:
        blockers.append(f"{row[0]} bib entrie(s) held on it")
    return blockers


def _retire_cite_pattern(conn: Any, ref: Ref) -> str:
    """Postgres regexp matching every chunk-text cite form that can name
    ``ref``: the ``[<kind><id>]`` handle, the handle inside a ``>``/``+``
    pin list, and the ``§<cite_key>`` sugar (cite_key read live — a stub
    without one simply gets no ``§`` alternative)."""
    row = conn.execute(
        "SELECT id_value FROM ref_identifiers "
        "WHERE ref_id = %s AND id_kind = 'cite_key' "
        "ORDER BY created_at, id_value LIMIT 1",
        (ref.id,),
    ).fetchone()
    handle = handle_registry.format_handle(ref.kind, ref.id)
    alts = [rf"\[{handle}\]", rf"[,>+]{handle}[\],]"]
    if row is not None and row[0]:
        slug = re.escape(str(row[0]))
        alts.append(rf"§{slug}([^A-Za-z0-9_-]|$)")
    return "|".join(alts)


def _parse_sentence_window(seg: str) -> tuple[int, int | None] | None:
    """Chunk-local span window for the resumable sentences read.

    ``s40`` → ``(40, 40)``; ``s40..80`` → ``(40, 80)``; ``s40..`` →
    ``(40, None)`` (open end). The numbering is the chunk-local ``s<N>``
    the anchor machinery uses, so a windowed read keeps the original
    indices (``s40..80`` prints ``s40:``, ``s41:``, …, never renumbered).
    ``None`` when ``seg`` isn't a window."""
    m = _SENTENCE_WINDOW_RE.fullmatch(seg)
    if m is None:
        return None
    lo = int(m.group(1))
    if m.group(2) is None:
        return (lo, lo)
    hi = m.group(3)
    if hi == "":
        return (lo, None)
    hi_n = int(hi)
    if hi_n < lo:
        return None
    return (lo, hi_n)


def _parse_paper_id(
    raw: str,
    kind: str = "paper",
) -> tuple[str, tuple[int, int] | None, str | None, tuple[int, int | None] | None]:
    """Return (slug, chunk_range, view, sentence_window).

    ``kind`` is the caller-requested kind (``paper`` / ``cfp`` / …) so the
    error messages echo what the caller asked for rather than the internal
    ``paper`` handler name (gr48511).

    ``slug`` is mandatory. Both ``chunk_range`` and ``view`` may be set
    when the id carries both — e.g. ``slug~46..105/toc`` is the
    drill-down form (TOC scoped to that block range) and
    ``slug~38/sentences`` is the chunk-scoped numbered-sentence read.
    For plain chunk selectors (``slug~38``) view is ``None``; for plain
    view paths (``slug/cite/bib``) chunk_range is ``None``.
    ``sentence_window`` is set only on the sentences view's resumable
    form, ``slug~38/sentences/s40..80`` (gr716229): it selects chunk-local
    span indices and is returned separately so range-scoped views keep
    their three-part shape at every other call site.
    """
    # Friendly redirect for the cross-kind list-view shape. Numeric
    # kinds (memory, todo, ...) accept ``id='/recent'`` for their
    # listing, so a 7B caller learning the convention from one kind
    # naturally retries it on paper. The MCP critic flagged the
    # generic "invalid paper id" reply as a footgun — it sent the
    # caller down a slug-fixup detour when the actual fix is "drop
    # the id=, papers list via the bare get". (Critic MINOR #7.)
    if isinstance(raw, str) and raw.startswith("/"):
        raise BadInput(
            f"{kind} has no list view {raw!r} - list-view paths are "
            "specific to numeric kinds (memory/todo/anki/...)",
            next=(
                f"{kind} doesn't accept '/recent' - use the bare list shape: "
                f"{render_verb('get', kind)}"
            ),
        )
    m = _SLUG_RE.match(raw)
    if not m:
        raise BadInput(
            f"invalid paper id: {raw!r}",
            next="paper ids look like 'wang2020state' or 'wang2020state~38'",
        )
    slug, rest = m.group(1), m.group(2)
    # The slug regex is permissive at the right edge — `[a-z0-9][a-z0-9-]*`
    # matches the *prefix*, then `(.*)` swallows whatever's left. So
    # `nonexistent_paper_xyz` parses as slug='nonexistent' + rest='_paper_xyz'.
    # The rest then doesn't start with `~` or `/` and falls through to
    # the generic "unparseable" error at the bottom — which doesn't
    # name the actual rule. The MCP critic flagged this: a 7B model
    # using snake_case sees BadInput instead of NotFound and goes down
    # the wrong recovery branch. Catch the underscore case explicitly
    # before the chunk/view logic gets a chance. (Critic MINOR m3.)
    if rest and not rest.startswith(("~", "/")):
        first_bad = rest[0]
        if first_bad == "_":
            raise BadInput(
                f"paper slug contains '_' (illegal): {raw!r}",
                next=(
                    "paper slugs are lowercase a-z + digits + '-' only - "
                    "no underscores. Most slugs look like 'wang2020state'"
                ),
            )
        raise BadInput(
            f"paper slug contains illegal {first_bad!r}: {raw!r}",
            next="paper slugs match [a-z0-9-]+ (e.g. 'wang2020state')",
        )

    if not rest:
        return slug, None, None, None

    chunk_range: tuple[int, int] | None = None
    if rest.startswith("~"):
        # Split selector from optional view path: ``~46..105/toc``.
        sel_and_path = rest[1:]
        if "/" in sel_and_path:
            sel, _, path_part = sel_and_path.partition("/")
            rest_after_sel = "/" + path_part
        else:
            sel = sel_and_path
            rest_after_sel = ""

        chunk_range = parse_block_selector(sel, raw=raw)

        if not rest_after_sel:
            return slug, chunk_range, None, None
        rest = rest_after_sel

    if rest.startswith("/"):
        parts = tuple(rest[1:].split("/"))
        view = _VIEW_PATH_ALIASES.get(parts)
        if view is None and len(parts) == 2:
            # The resumable sentence read: ``slug~38/sentences/s40..80``
            # resumes the numbered read at chunk-local span s40 (gr716229).
            # The renderer's PRECIS_MAX_BODY_BYTES cut emits exactly this
            # form; numbering stays chunk-local, so a window never
            # renumbers. Only the sentences view takes a window.
            base = _VIEW_PATH_ALIASES.get(parts[:1])
            window = _parse_sentence_window(parts[1])
            if base == "sentences" and window is not None:
                return slug, chunk_range, "sentences", window
        if view is None:
            # Specific hint for the figure family — the MCP critic
            # flagged ``slug/fig/N`` as failing silently with a
            # generic "unknown view" error. ``slug/figures`` resolves
            # via _VIEW_PATH_ALIASES above; only the singular aliases
            # land here. Point them at the caption index. (Critic
            # MAJOR #4.)
            if parts and parts[0] in ("fig", "figure"):
                raise BadInput(
                    f"figure view path {raw!r} not implemented",
                    options=list(_SUPPORTED_VIEWS),
                    next=(
                        "use view='figures' (or id='<slug>/figures') for "
                        "the figure-caption index. Figure binaries aren't "
                        "served - read the caption chunk by handle. See "
                        "'Figures' in precis-paper-help."
                    ),
                )
            raise BadInput(
                f"unknown view path: {raw!r}",
                options=list(_SUPPORTED_VIEWS),
                next="see precis-paper-help for the supported view paths",
            )
        return slug, chunk_range, view, None

    raise BadInput(
        f"unparseable paper id: {raw!r}",
        next="format: <slug> | <slug>~N | <slug>~N..M | <slug>/<view> | <slug>~N..M/<view>",
    )


# Author + citation + inline-markup helpers moved to
# ``precis.handlers._paper_format`` (2026-06-05). The symbols
# ``_author_names``, ``_format_authors``, ``_render_citation``,
# ``_clean_inline_text``, ``_latex_escape`` are imported at the top of
# this file; tests previously reaching them via
# ``precis.handlers.paper`` should import from ``_paper_format`` now.


# ---------------------------------------------------------------------------
# View aliasing + abstract sanitisation
# ---------------------------------------------------------------------------


# Kwarg ``view=`` accepts the same vocabulary as the id-path form so that
# ``view='cite/bib'`` and ``id='slug/cite/bib'`` resolve identically.
# Without this, an agent that copied an id like ``slug/cite/bib`` from a
# docstring and then split it into id+view ended up with an Unsupported
# error — the asymmetry the MCP critic flagged.
_VIEW_KWARG_ALIASES: dict[str, str] = {
    "bibtex": "bibtex",
    "ris": "ris",
    "endnote": "endnote",
    "abstract": "abstract",
    "toc": "toc",
    "summaries": "summaries",
    "cite/bib": "bibtex",
    "cite/bibtex": "bibtex",
    "cite/ris": "ris",
    "cite/endnote": "endnote",
    # The note timeline reads 'notes' as 'comments' — the stored
    # chunk_kind is paper_note but the timeline machinery's vocabulary
    # is comments (gr521094).
    "notes": "comments",
    # Callers guess 'references' for the paper's own reference list
    # (gr725288) — same view as 'refs'.
    "references": "refs",
}


#: View names that read as the default render (the ref-level overview,
#: or the addressed chunk). ``meta`` joins them (gr551843): agents reach
#: for it wanting the bibliographic card — title / authors / journal /
#: year / doi — and the overview *is* that card, the one reading the
#: word has on a paper.
_VIEW_NOOP_ALIASES: frozenset[str] = frozenset({"text", "body", "full", "meta"})


def _normalise_view(view: str | None) -> str | None:
    """Canonicalise the ``view`` argument.

    Accepts both bare names (``'bibtex'``) and slash-paths
    (``'cite/bib'``). Returns the canonical bare name. Unknown views
    pass through verbatim so the renderer can produce its own
    ``Unsupported`` error with the supported-options list.

    ``view='text'``, ``'body'``, ``'full'`` are treated as no-ops —
    they map to ``None``. Workers reach for ``view='text'`` as the
    natural way to ask for chunk bytes (``id='slug~13', view='text'``);
    rather than fight that mental model and emit ``Unsupported``,
    accept it as a synonym for "render the addressed scope using the
    default renderer". With a chunk selector this gives the chunk
    text; without one it gives the paper overview.
    """
    if view is None:
        return None
    if view in _VIEW_NOOP_ALIASES:
        return None
    return _VIEW_KWARG_ALIASES.get(view, view)


# JATS-stripping (``_strip_jats``) and figure-and-caption coalescing
# (``_is_image_only_block`` / ``_looks_like_caption`` /
# ``_render_block_body`` / ``_chunk_keywords_or_caption`` /
# ``_scrub_block_text``) moved to ``precis.handlers._paper_text``
# (2026-06-05). Imported at the top of this file; tests previously
# reaching them via ``precis.handlers.paper`` should import from
# ``_paper_text`` now.


__all__ = ["PaperHandler"]
