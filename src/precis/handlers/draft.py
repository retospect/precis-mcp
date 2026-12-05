"""DraftHandler — the editable document kind.

A `draft` is a slug-addressed ref whose body chunks are mutable in
structure (reorder/reparent) and text — the one deliberate exception
to the append-only body-chunk invariant. The document lives IN the
chunk store so all chunk infra (embed, keywords, search, TOC, windows)
works on it for free; safety comes from four orthogonal columns:
addresses are the immutable ``chunk_id`` (hierarchy in
``parent_chunk_id``, order in fractional ``pos``), so a move never
touches text, and a text edit bumps ``content_sha`` so derived rows
re-derive instead of going stale. The handler wraps the
:class:`~precis.store._draft_ops.DraftStore` store ops (``store.drafts``)
behind the existing path verbs (``draft/put``, ``draft/get``, …) — **no new
verbs**:

- ``put``   — create a draft (`project=`, born with a title heading) or
  add a chunk (`chunk_kind=`, `text=`, placed by `at=`; `id=` may be a
  `dc<id>` anchor — insert after that chunk); `terms=[...]` batches
  many `chunk_kind='term'` leaves in one transaction. `chunks=[...]`
  batches mixed kinds and preserves one receipt handle per entry, even
  when a markdown list expands into a tree. Placement is checked inside
  the transaction so later entries can see earlier inserts.
- ``get``   — list drafts (no id), a draft's outline (`id='<slug>'`), or
  a chunk verbatim with a relative window (`id='dc<id>'`, `dc<id>-2..3`).
- ``edit``  — change a chunk's text (`text=`), move it (`move=`), or
  replace a block's own content while keeping its child subsections
  (`mode='replace-content'`).
- ``delete``— soft-retire a chunk (`mode='cascade'|'promote'` for a
  heading with children), or the whole document when `id=` is
  ref-level (slug / ref id).

Chunks are addressed by the computed ``dc<chunk_id>`` handle (the legacy ``¶<base58>`` still resolves during the transition); the draft
itself by its slug (the universal ``id=``). See ``precis-draft-help``.

TOON replacement receipts count kept, added and retired live row/column IDs,
including in dry runs. Filtered grids can otherwise hide accidental retirement;
omitted calculated columns that survive replacement count as kept.

Draft table pages fit whole rows after runtime reserves suffix bytes.
Continuation offsets count selected rows so projections and filters survive
the page boundary.

Text write receipts isolate advisory database reads after commit: losing a
connection while building hygiene hints must preserve the landed handles and
revision hash, otherwise callers may retry and duplicate committed prose.
Write failures themselves still propagate; the advisory guard never wraps
the mutation.
"""

from __future__ import annotations

import base64
import binascii
import itertools
import json
import logging
import re
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC
from typing import Any, ClassVar

from psycopg import Connection

from precis._result_budget import (
    body_bytes,
    result_context_cap,
    size_cell,
)
from precis.dispatch import Hub, InitError
from precis.draft import lint as _draft_lint
from precis.draft.scaffolds import SCAFFOLDS as _SCAFFOLDS
from precis.errors import (
    BadInput,
    NotFound,
    PrecisError,
    ResultBudgetExceeded,
    Unsupported,
)
from precis.format import render_agent_table
from precis.handlers._eye import EYE_LADDER, eye_body, is_eye_view
from precis.handlers._interpret import interpreted
from precis.handlers._numeric_ref import BATCH_ID_CAP, _id_batch_next
from precis.handlers._slice_args import slice_window
from precis.handlers._slug_ref_shared import (
    render_slug_ref_list,
    resolve_live_slug_ref,
)
from precis.mcpd.verbcall import render_verb
from precis.protocol import ArgsSpec, Handler, KindSpec
from precis.response import Response, ResponseImage
from precis.store import SEMANTIC_DISTANCE_FLOOR, Link, Ref
from precis.store._draft_ops import (
    _HEADING_LINE_RE,
    DraftChunk,
    content_sha,
    own_content_sha,
)
from precis.utils import draft_regex, handle_registry, record_frame
from precis.utils.authors import author_names, to_author_dicts
from precis.utils.edit_resolve import format_unified_diff, normalize_dry_run
from precis.utils.embed_query import query_vec_for
from precis.utils.link_tag_ops import (
    apply_link_ops,
    format_link_tag_ack,
    require_link_target,
    validate_link_mode,
)
from precis.utils.match_all import fold_match_all_q
from precis.utils.record_cite import record_cite_handles, record_type_of
from precis.utils.search_merge import (
    SearchHit,
    block_hits_to_search_hits,
    ref_hits_to_search_hits,
    scores_are_distances,
)
from precis.utils.table_data import (
    TABLE_CTRL_RE,
    cell_scalar,
    ctrl_cells,
    find_replace_cells,
    infer_scalar,
    normalize_table,
    parse_markdown_table,
    patch_latex_table_text,
    resolve_cell,
    set_cell,
    split_cell_address,
    strict_markdown_table,
    table_ids_line,
    table_payload,
    table_to_markdown,
)
from precis.utils.table_formula import (
    evaluate_table,
    table_footer_line,
    table_stats,
)
from precis.utils.table_toon import (
    REPLY_ROW_CAP,
    apply_patch,
    check_table_base,
    journal_append,
    op_add_column,
    op_drop_column,
    op_drop_rows,
    op_insert_rows,
    op_move_column,
    op_move_row,
    op_rename_column,
    op_sort_rows,
    table_content_hash,
    table_diff,
    table_from_toon,
    table_toon,
)

log = logging.getLogger(__name__)


@contextmanager
def _write_advisories() -> Iterator[list[str]]:
    """Keep an already committed write's receipt if optional reads fail."""
    notices: list[str] = []
    try:
        yield notices
    except Exception:
        log.warning("draft: write committed but receipt hints failed", exc_info=True)
        notices.append(
            "\nWrite committed; advisory hints unavailable. Do not retry the write."
        )


# A bare draft chunk handle: the universal handle ``dc<chunk_id>``
# or the legacy ``¶<base58>`` form. Relative navigation (``^`` / ``+N`` /
# ``-lo..hi``) is parsed separately via ``handle_registry.parse_relative``.
_CHUNK_HANDLE = re.compile(r"^(?:dc(?P<cid>\d+)|¶(?P<h>[A-Za-z0-9]+))$")

#: Recognises a draft chunk handle — bare or with a relative-nav
#: operator (``^``/``+``/``-``/``..``) — used to tell a chunk handle from a
#: draft slug in ``get`` / ``search``.
_DRAFT_CHUNK_HANDLE_RE = re.compile(r"^(?:dc\d+|¶[A-Za-z0-9]+)(?:[+\-^].*|\.\..*)?$")

#: Relations an owning *process* (a quest today, per its module
#: docstring any ref) uses to mark a ``draft`` as its machine-managed
#: body — mirrors ``precis.quest.dossier``'s private ``_RELATION`` /
#: ``_PAPER_RELATION`` (duplicated, not imported: the guard below is
#: enforced independently of quest internals, at the agent-facing
#: handler boundary, so it can't be defeated by anything that changes
#: on the quest side). A draft that is the SOURCE of either link
#: (``draft --dossier-of/paper-of--> owner``) is off-limits to
#: ``put``/``edit``/``delete`` through this handler — see
#: :meth:`DraftHandler._refuse_if_machine_owned` for why: a generic
#: draft-hygiene todo once executed against a quest dossier through
#: this exact surface, retiring its narrative AND its pinned ledger
#: chunk and silently losing the ledger's whole attempt tree
#: (quest 202469 / dossier 202546, Aug 2026).
_DOSSIER_RELATION = "dossier-of"
_PAPER_RELATION = "paper-of"
_MACHINE_OWNED_RELATIONS: tuple[str, ...] = (_DOSSIER_RELATION, _PAPER_RELATION)


def _is_draft_chunk_handle(s: str) -> bool:
    """True iff ``s`` addresses a draft chunk (``dc<id>`` / ``¶<base58>``,
    optionally with a relative operator)."""
    return bool(_DRAFT_CHUNK_HANDLE_RE.match(s.strip()))


def _chunk_display_text(chunk: Any) -> str:
    """``chunk.text`` as a read shows it: a table chunk's trailing
    ``ids:`` line is derived from ``meta.table`` at read time
    (spreadsheet-tables 1a — the stored text stays plain GFM so the ids
    never reach the embedding or ``content_sha``). A stored ``ids:``
    trailer (written while the line still lived in the text) is dropped
    first rather than printed twice — meta is the truth. Markdown tables
    are re-rendered from canonical cells without storage backslash escaping
    so LaTeX commands read verbatim; raw LaTeX tables keep their source."""
    text = chunk.text or ""
    if chunk.chunk_kind != "table":
        return text
    meta = chunk.meta or {}
    tbl = meta.get("table")
    if not isinstance(tbl, dict):
        return text
    lines = text.rstrip("\n").split("\n")
    if lines[-1].startswith("ids: "):
        text = "\n".join(lines[:-1])
    if tbl.get("header") and (parsed := parse_markdown_table(text)) is not None:
        text = table_to_markdown(
            tbl,
            caption=meta.get("caption") or parsed["caption"],
            escape_backslashes=False,
        )
    tail = "\n".join(
        line for line in (table_ids_line(tbl), table_footer_line(tbl)) if line
    )
    if not tail:
        return text
    return f"{text}\n{tail}" if text else tail


def _table_has_stable_ids(table: Any) -> bool:
    """Subset edits mint missing IDs, so their bases require a stored schema."""
    return isinstance(table, dict) and bool(table.get("columns")) and "rowmeta" in table


def _table_read_hint(dc: str) -> str:
    return (
        f"{render_verb('get', 'draft', id=dc, view='table', limit=10)}; "
        "use cols=['<column>'] to project columns or "
        "where='<column> == <value>' to filter rows"
    )


def _table_budget_warning(dc: str, *texts: str) -> str:
    """Trailing ``⚠ …exceeds the read budget`` ack note for a write that
    lands a grid a whole-chunk ``get`` cannot return — the follow-up read
    it names is the paginated ``view='table'`` (gr794781)."""
    read_cap = result_context_cap()
    size = max(body_bytes(t) for t in texts)
    if size <= read_cap:
        return ""
    return (
        f"\n⚠ Table is {size} bytes and exceeds the {read_cap}-byte "
        f"read budget.\nnext: {_table_read_hint(dc)}"
    )


def _landed_sha_line(text: str | None) -> str:
    """Trailing ``sha:<12>`` ack line for a text edit — the same short form
    ``get`` prints and ``edit(base_sha=)`` accepts. Computed over the text
    the store returned (what landed), so a chained edit needs no re-read."""
    return f"\nsha:{content_sha(text or '')[:12]}"


#: Job status → short display label for :func:`_summarize_job_counts`
#: (mirrors the STATUS closed-vocab job lifecycle: queued → submitted →
#: running → succeeded|failed|cancelled|cancel_requested). Insertion
#: order is the *source* status order, not the display order — see
#: ``_JOB_STATUS_LABEL_ORDER`` below for the latter (worth-a-look
#: statuses first: ok, failed, running, …).
_JOB_STATUS_LABELS: dict[str, str] = {
    "succeeded": "ok",
    "failed": "failed",
    "running": "running",
    "queued": "queued",
    "submitted": "submitted",
    "cancel_requested": "cancel_requested",
    "cancelled": "cancelled",
}

#: Display-label render order, deduped by first occurrence (several
#: statuses could in principle collapse to the same label). Must be
#: built from ``_JOB_STATUS_LABELS.values()``, not its keys — the keys
#: are raw statuses ("succeeded"), the labels are what actually lands
#: in the ``counts`` dict ("ok").
_JOB_STATUS_LABEL_ORDER: tuple[str, ...] = tuple(
    dict.fromkeys(_JOB_STATUS_LABELS.values())
)


#: Item heads shown on a collapsed outline row, and how far each is cut.
_LIST_GLOSS_HEADS = 3
_LIST_GLOSS_CHARS = 60


def _list_gloss(chunks: list[Any], container: Any) -> str:
    """The outline row for a collapsed list: how many items it holds
    (nested ones included) and the first few item heads, so the reader
    sees what the list is about without paying for every bullet."""
    ids = {container.chunk_id}
    items = 0
    heads: list[str] = []
    for c in chunks:
        if c.parent_chunk_id not in ids:
            continue
        ids.add(c.chunk_id)  # a descendant's children are in-subtree too
        if c.chunk_kind != "item":
            continue
        items += 1
        if c.parent_chunk_id == container.chunk_id and len(heads) < _LIST_GLOSS_HEADS:
            head = " ".join((c.text or "").split())
            if len(head) > _LIST_GLOSS_CHARS:
                head = head[:_LIST_GLOSS_CHARS].rstrip() + "…"
            heads.append(head)
    gloss = f"{items} item{'' if items == 1 else 's'}"
    if heads:
        gloss += ": " + " · ".join(heads)
    return gloss


def _summarize_job_counts(jobs: tuple[tuple[int, str], ...]) -> str:
    """Collapse a todo's child-job list to per-status counts.

    The draft outline's "Work in progress" block used to spell out
    every job (``job:187049 succeeded, job:187242 succeeded, …``) —
    for a todo with 20 retries that's 20 comma-joined entries per line,
    which alone pushed the outline into pagination (gr192827 item 3).
    Callers care about the *shape* of the retry history (how many
    landed, how many are still stuck), not each job id, so this
    renders ``"5 ok / 1 failed / 1 running"`` instead.
    """
    if not jobs:
        return ""
    counts: dict[str, int] = {}
    for _job_id, status in jobs:
        label = _JOB_STATUS_LABELS.get(status, status)
        counts[label] = counts.get(label, 0) + 1
    ordered = [
        f"{counts[label]} {label}"
        for label in _JOB_STATUS_LABEL_ORDER
        if label in counts
    ]
    # Any status outside the known lifecycle (future vocab addition)
    # still renders, just after the recognised ones, in first-seen order.
    extra = [
        f"{n} {label}"
        for label, n in counts.items()
        if label not in _JOB_STATUS_LABEL_ORDER
    ]
    return " / ".join(ordered + extra)


def _facts_deferred(body: str, deferred: int) -> str:
    """Append the facts-cap note to a write reply's body (gr520243)."""
    if not deferred:
        return body
    from precis.vendor import datasheets

    return body + "\n" + datasheets.facts_deferred_note(deferred)


#: A figure's origin class — drives the clearance gate. ``original``
#: is ours; ``own_graph`` is generated from data (ships a data supplement);
#: ``third_party`` is reused under a publisher permission (carries the paper-trail).
_FIGURE_ORIGINS = ("original", "own_graph", "third_party")

#: magic-byte → mime sniff for a pasted image when ``mime=`` is omitted.
_MAGIC_MIME: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


#: A 1×1 transparent PNG, the deferred-image placeholder for a computed graph
#: figure — there's always a `chunk_blobs` row so the reader/export
#: never hit a missing blob; the render pass overwrites it with the real chart.
_PLACEHOLDER_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def _blob_image(
    blob: tuple[bytes, str] | None,
) -> tuple[ResponseImage, ...]:
    """A ``chunk_blobs`` row as a ``Response.images`` payload — the figure's
    rendered/stored image delivered back through the calling surface
    (td594437). ``()`` when the row is missing or not an image mime."""
    if not blob or not blob[1].startswith("image/"):
        return ()
    return (ResponseImage(data=blob[0], mime=blob[1]),)


def _looks_like_svg(raw: bytes) -> bool:
    """True for SVG bytes (the ``blob``-SVG medium). SVG is
    text/XML, not magic-byte sniffable, so peek at the leading window: a
    ``<svg`` root, or an XML prolog followed by an ``<svg`` element."""
    head = raw.lstrip()
    if head[:3] == b"\xef\xbb\xbf":  # UTF-8 BOM
        head = head[3:].lstrip()
    low = head[:256].lower()
    return low.startswith(b"<svg") or (
        low.startswith(b"<?xml") and b"<svg" in raw[:4096].lower()
    )


def _sniff_mime(raw: bytes) -> str:
    """Best-effort image mime from magic bytes; WEBP needs the RIFF check;
    SVG is sniffed from its XML markup."""
    for sig, mime in _MAGIC_MIME:
        if raw.startswith(sig):
            return mime
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if _looks_like_svg(raw):
        return "image/svg+xml"
    return "application/octet-stream"


def _sanitize_svg_bytes(raw: bytes) -> bytes:
    """Compile-check + sanitize SVG figure bytes before they land in
    ``chunk_blobs`` (the figure medium axis — SVG is a trust boundary: it can carry
    ``<script>`` / ``on*`` handlers / ``javascript:`` hrefs). Reuses the figure
    kind's sanitizer so the rule is single-sourced. Raises ``BadInput`` on
    non-UTF-8 or unparseable markup."""
    from precis.figure.svg import SvgError, parse_error, sanitize_svg

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BadInput(
            "an SVG figure must be UTF-8 text",
            next="save the SVG as UTF-8 (strip any UTF-16/BOM) and pass it "
            "base64-encoded in image=",
        ) from exc
    err = parse_error(text)
    if err is not None:
        raise BadInput(
            f"invalid SVG figure: {err}",
            next="fix the SVG markup at the error named above, then retry the "
            'same create {"path": "draft/put", "image": "<b64>"}',
        )
    try:
        return sanitize_svg(text).encode("utf-8")
    except SvgError as exc:  # pragma: no cover — parse_error already guards
        raise BadInput(
            f"invalid SVG figure: {exc}",
            next="fix the SVG markup at the error named above, then retry the "
            'same create {"path": "draft/put", "image": "<b64>"}',
        ) from exc


_AUTHORING_ON = frozenset({"on", "true", "1", "yes", "enable", "enabled"})
_AUTHORING_OFF = frozenset({"off", "false", "0", "no", "disable", "disabled"})


def _coerce_authoring(v: bool | str) -> bool:
    """Coerce ``edit(kind='draft', authoring=…)`` to a bool. A real bool
    passes through; a string is matched case/whitespace-insensitively
    against on/off synonyms; anything else is rejected."""
    if isinstance(v, bool):
        return v
    key = str(v).strip().lower()
    if key in _AUTHORING_ON:
        return True
    if key in _AUTHORING_OFF:
        return False
    raise BadInput(
        f"authoring={v!r} not understood",
        next='create {"path": "draft/edit", "id": "<slug>", "authoring": "on"}  # or \'off\' / True / False',
    )


#: A BCP-47-shaped document-language tag (``en-GB``, ``de``): a 2–3-letter
#: primary subtag, then optional 1–8-char subtags (gr725247 — the Word
#: export writes the tag into ``w:lang`` so Word spell-checks the draft in
#: its own language instead of flagging every British spelling).
_LANGUAGE_TAG = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{1,8})*$")


def _coerce_language(v: str) -> str | None:
    """``edit(kind='draft', language=…)`` → the stored tag, or ``None`` for
    an empty string (the clear-a-key convention pops ``ref.meta
    ['language']``)."""
    tag = str(v).strip()
    if not tag:
        return None
    # Word core properties cap strings at 255 characters; refuse before
    # persisting a value that would make this draft impossible to export.
    if len(tag) > 255:
        raise BadInput(
            "language tag must be at most 255 characters",
            next='create {"path": "draft/edit", "id": "<slug>", "language": "en-GB"}',
        )
    if not _LANGUAGE_TAG.fullmatch(tag):
        raise BadInput(
            f"language={v!r} is not a language tag like 'en-GB'",
            next='create {"path": "draft/edit", "id": "<slug>", "language": "en-GB"}',
        )
    return tag


#: The ``draft_refresh`` scanner's opt-in subdict under ``ref.meta``
#: (gr662152): ``enabled`` is the flag
#: :func:`precis.workers.draft_refresh_scan._opted_in_drafts` gates on,
#: ``staleness_days`` overrides its 14-day section-staleness default.
_DRAFT_REFRESH_META_KEYS = frozenset({"enabled", "staleness_days"})


def _coerce_on_off(v: Any, what: str) -> bool:
    """A ref.meta flag value → bool: a real bool, or a string from the
    same on/off synonym sets ``_coerce_authoring`` accepts. ``what``
    names the flag in the refusal."""
    if isinstance(v, bool):
        return v
    key = str(v).strip().lower()
    if key in _AUTHORING_ON:
        return True
    if key in _AUTHORING_OFF:
        return False
    raise BadInput(
        f"{what} must be a boolean, got {v!r}",
        next="meta={'draft_refresh': {'enabled': False}}",
    )


def _coerce_staleness_days(v: Any) -> int:
    """``draft_refresh.staleness_days`` → a positive int (a bool or a
    non-numeric value refuses; a digit string coerces)."""
    days: int | None = None
    if isinstance(v, int) and not isinstance(v, bool):
        days = v
    elif isinstance(v, str):
        try:
            days = int(v.strip())
        except ValueError:
            days = None
    if days is None or days < 1:
        raise BadInput(
            f"draft_refresh.staleness_days must be a positive int, got {v!r}",
            next="meta={'draft_refresh': {'staleness_days': 14}}",
        )
    return days


def _coerce_draft_refresh_meta(raw: Any, current: Any) -> dict[str, Any] | None:
    """Validate + merge a ref-level ``meta={'draft_refresh': …}`` patch —
    the missing opt-out door from gr662152 (the scanner's opt-in subdict
    could be set at ``put`` or by hand, but the ref-level
    ``edit(meta=…)`` allowlist took only ``pronunciation``, so once a
    draft was in there was no MCP way back out).

    Returns the MERGED subdict to store: a merge inside the key, not the
    wholesale replace ``patch_ref_meta`` applies per top-level key, so
    ``{'enabled': False}`` opts out WITHOUT dropping a custom
    ``staleness_days``. ``raw=None`` returns ``None`` — the outer
    clear-a-key convention pops the whole subdict (a full opt-out).
    Inside the dict, ``enabled`` takes a bool or an on/off string,
    ``staleness_days`` a positive int; a subkey set to ``None`` pops it
    (``{'staleness_days': None}`` resets to the default). Unknown keys,
    an empty dict and wrong types are refused — this is the scanner's
    config contract, not a free-form bag."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or not raw:
        raise BadInput(
            "meta['draft_refresh'] must be a non-empty dict like "
            "{'enabled': False} — None clears the whole subdict",
            next='create {"path": "draft/edit", "id": "<slug>", "meta": {"draft_refresh": {"enabled": false}}}',
        )
    merged = dict(current) if isinstance(current, dict) else {}
    for key, val in raw.items():
        if key not in _DRAFT_REFRESH_META_KEYS:
            raise BadInput(
                f"meta['draft_refresh'] has no key {key!r} — accepts "
                f"{sorted(_DRAFT_REFRESH_META_KEYS)}",
                next='create {"path": "draft/edit", "id": "<slug>", "meta": {"draft_refresh": {"enabled": false}}}',
            )
        if val is None:
            merged.pop(key, None)  # clear-a-key: reset to the default
        elif key == "enabled":
            merged[key] = _coerce_on_off(val, "draft_refresh.enabled")
        else:
            merged[key] = _coerce_staleness_days(val)
    return merged


def _coerce_word_target(
    raw: dict[str, Any], what: str = "word_target"
) -> tuple[int, int] | None:
    """Validate an ``edit(word_target=…)`` (or ``char_target``) payload →
    ``(min, max)`` or ``None`` (clear). ``{}`` / both-bounds-absent clears;
    a present bound must be a non-negative int and ``min <= max``."""
    if not isinstance(raw, dict):
        raise BadInput(
            f"{what} must be a dict like {{'min':200,'max':400}}",
            next=f"{render_verb('edit', 'draft', id='dc<heading>', **{what: {'min': 200, 'max': 400}})}",
        )
    if not raw:
        return None
    lo_raw = raw.get("min")
    hi_raw = raw.get("max")
    if lo_raw is None and hi_raw is None:
        return None
    try:
        lo = int(lo_raw) if lo_raw is not None else 0
        hi = int(hi_raw) if hi_raw is not None else 10**9
    except (TypeError, ValueError):
        raise BadInput(
            f"{what} min/max must be integers",
            next=f"{render_verb('edit', 'draft', id='dc<heading>', **{what: {'min': 200, 'max': 400}})}",
        ) from None
    if lo < 0 or hi < 0:
        raise BadInput(
            f"{what} min/max must be non-negative",
            next=f"{render_verb('edit', 'draft', id='dc<heading>', **{what: {'min': 200, 'max': 400}})}",
        )
    if lo > hi:
        raise BadInput(
            f"{what} min={lo} exceeds max={hi}",
            next=f"{render_verb('edit', 'draft', id='dc<heading>', **{what: {'min': 200, 'max': 400}})}",
        )
    return (lo, hi)


def _cell_write_value(cell: Any, text: Any, dc: str) -> Any:
    """The new value a ``cell=`` write carries — ``text=``, or ``'value'``
    inside the ``{'row','col','value'}`` dict (gr592840). Both given
    refuse (the write would be ambiguous); neither given refuses. A
    non-scalar dict ``'value'`` refuses here rather than inside
    :func:`set_cell`'s normalise — that refusal gets re-aimed at stored
    offenders by :func:`_stored_ctrl_hint`, which would misname this
    one. One gate for both edit paths: the canonical write uses the
    returned value, the LaTeX-source conversion calls it for the
    refusal alone — an invalid call must be refused BEFORE that lossy
    write lands, not after."""
    if isinstance(cell, dict) and "value" in cell:
        if text is not None:
            raise BadInput(
                "the new value was supplied twice — 'value' inside "
                "the cell dict and text=; pass one",
                next=f"{render_verb('edit', 'draft', id=dc, cell={'row': '<row-id>', 'col': '<col-id>', 'value': '…'})}",
            )
        cell_scalar(cell["value"])  # validates; set_cell applies it again
        return cell["value"]
    if text is None:
        raise BadInput(
            "cell= addresses one field and needs its new value "
            "— text=, or 'value' inside the cell dict",
            next=f"{render_verb('edit', 'draft', id=dc, cell={'row': '<row-id>', 'col': '<col-id>', 'value': '…'})}",
        )
    return str(text)


def _stored_ctrl_hint(
    exc: BadInput, cur_table: Any, dc: str, *, skip: Any = None
) -> BadInput:
    """Re-aim a control-character refusal at its stored causes. Every
    structure op re-normalises the stored grid together with the
    incoming write, so cells that landed before the gate existed
    refuse the whole edit — but "strip the control character" is no
    answer when the offenders aren't in the caller's input. When the
    stored table holds such cells, return a refusal that names them
    all (``row.col``, each stored value capped at 80 chars + ellipsis)
    and whose ``next=`` spells out one ``cell=`` repair per cell;
    otherwise return ``exc`` unchanged. ``skip`` is the ``cell=``
    address whose repair is in flight — that cell is already being
    rewritten, so naming it again would loop the caller back onto the
    same repair."""
    if "control character" not in str(exc.cause) or not isinstance(cur_table, dict):
        return exc
    skip_ids: tuple[str, str] | None = None
    if skip is not None:
        # resolve the '<row-id>.<col-id>' (or column-name, or dict-form)
        # address to the stored ids — a failed resolve just means no skip
        try:
            row_i, col_i = resolve_cell(cur_table, skip)
        except BadInput:
            pass
        else:
            rowmeta = cur_table.get("rowmeta") or []
            columns = cur_table.get("columns") or []
            rid = rowmeta[row_i].get("id") if row_i < len(rowmeta) else None
            cid = columns[col_i].get("id") if col_i < len(columns) else None
            if rid and cid:
                skip_ids = (str(rid), str(cid))
    hits = [h for h in ctrl_cells(cur_table) if (h[0], h[1]) != skip_ids]
    if not hits:
        return exc
    named = [
        f"{rid}.{cid} {(raw[:80] + '…') if len(raw) > 80 else raw!r}"
        for rid, cid, raw in hits
    ]
    repairs = [
        f"{render_verb('edit', 'draft', id=dc, cell=f'{rid}.{cid}', text=TABLE_CTRL_RE.sub('', raw))}"
        for rid, cid, raw in hits
    ]
    if len(hits) == 1:
        cause = (
            f"stored cell {named[0]} contains a control character — "
            "the stored value predates the write gate"
        )
    else:
        cause = (
            f"stored cells {', '.join(named)} contain control "
            "characters — the stored values predate the write gate"
        )
    return BadInput(cause, next=repairs[0] if len(repairs) == 1 else repairs)


def _is_separator_put(chunk_kind: str | None, meta: dict[str, Any] | None) -> bool:
    """A titleless heading whose ``meta.style`` is a silent separator (a
    scene break) — the one chunk a put may add with empty ``text``."""
    from precis.draft.separators import SEPARATOR_STYLES

    return chunk_kind == "heading" and (meta or {}).get("style") in SEPARATOR_STYLES


class DraftHandler(Handler):
    #: ``get(id='<draft>', q='…')`` is find-in-ref (gr486840).
    supports_find_in_ref = True

    #: args= keys each verb reads out of ``args`` (gr475332); dispatch
    #: rejects any other key. Keep in step with the verb bodies.
    ARGS: ClassVar[dict[str, ArgsSpec]] = {
        "put": ArgsSpec(
            {
                # the cite-gap dismiss door (gr690331 §4) —
                # args={'cite_gap_dismiss': 'pa<N>', 'reason': '…'}
                "cite_gap_dismiss",
                "reason",
            }
        ),
        "get": ArgsSpec(
            {
                "meta_key",
                "limit",
                "offset",
                "page",
                "page_size",
                "rel",
                "of_kind",
                # view='links' exact continuation (gr627629)
                "cursor",
                # view='citations' diff mode (gr524227)
                "against",
                # view='cited-papers' filter and check-now (gr725269)
                "only",
                "check",
                "handles",
                "by_section",
                # spreadsheet-tables 1b — view='toon'/'table' filters
                "cols",
                "rows",
                "where",
            }
        ),
        "edit": ArgsSpec(
            {
                "char_target",
                # spreadsheet-tables 1b — TOON patch/replace + structure
                # ops on chunk_kind='table' chunks (ride args=).
                "patch",
                "toon",
                "base",
                "add_column",
                "drop_column",
                "rename_column",
                "move_column",
                "move_row",
                "rows",
                "at",
                "drop_rows",
                "sort",
            }
        ),
    }

    #: ``edit(id=[...])`` repeats the same edit per id in one transaction
    #: (gr514482); the method itself keeps its scalar-id signature.
    edit_id_list: ClassVar[str] = "repeat"

    spec: ClassVar[KindSpec] = KindSpec(
        kind="draft",
        title="Draft",
        description=(
            "Editable, chunk-native document. put creates a "
            "draft (project=, born with a title heading), forks one "
            "(copy_of=<src-slug>, project=<todo|new-title>: deep-copies "
            "chunks + hierarchy + links into a new draft, source untouched; "
            "project= an int/todo:N binds an existing project, any other "
            "string mints a fresh one titled that), or adds a chunk "
            "(chunk_kind=, text=, at={first|last|into|before|after}; "
            "id='dc<chunk>' inserts after that chunk); get "
            "lists / outlines / reads a chunk window dc<id>-B+A; search "
            "(q=, mode=lexical|semantic|hybrid|regex, scope=slug|dc<id>, "
            "headings_only=) over prose — mode=regex is a literal grep; edit "
            "changes text, moves (move=), rewrites a block's own content "
            "keeping its child subsections (mode='replace-content', "
            "base_sha= the read view's span-sha:), renames the document "
            "(title=, syncs refs.title + the title heading), sets a heading's "
            "section style (style=<skill>), or regex-substitutes across a "
            "draft/section (sub={find,replace}, dry-run unless apply=True); "
            "delete soft-retires a chunk (mode=cascade|promote), or the "
            "whole draft when id= is the slug. Chunks "
            "addressed by dc<chunk_id> (legacy ¶handle still resolves). "
            "See precis-draft-help."
        ),
        supports_get=True,
        supports_search=True,
        supports_search_hits=True,
        supports_put=True,
        supports_edit=True,
        supports_delete=True,
        supports_link=True,
        is_numeric=False,
        id_required=False,
        note_like=True,
        placement="artifact",
        views=("toc", "links", "raw", "log"),
    )

    def __init__(self, *, hub: Hub) -> None:
        if hub.store is None:
            raise InitError("draft: store required")
        self.store = hub.store
        self.embedder = hub.embedder

    #: Relations a draft accepts through the generic (non-placement)
    #: ``apply_link_ops`` path. Deliberately narrow — cross-references
    #: between drafts still live in prose, not this verb (the autolinker
    #: on ``edit`` handles those). This set is for whole-draft links.
    _GENERIC_LINK_RELS: ClassVar[frozenset[str]] = frozenset({"serves", "draft-of"})

    #: ref.meta keys ``edit(kind='draft', id=<slug>, meta=…)`` may patch
    #: at the REF level (``id`` names the draft, not a chunk) — gr345334.
    #: Narrow by design: everything else in ref.meta is either internal
    #: (``authoring_enabled``) or already has its own dedicated edit
    #: kwarg (``title=``, ``authors=``) and shouldn't gain a second,
    #: untyped door through here. ``draft_refresh`` joined for gr662152
    #: (the scanner opt-in had no edit door) but stays typed: the value
    #: goes through ``_coerce_draft_refresh_meta``, which validates the
    #: subdict and merges it — unlike ``pronunciation``'s wholesale
    #: replace. ``covers`` (gr690331) declares the classifier categories
    #: the draft covers for the cite-gap audit — a slug list validated
    #: against the taxonomy by ``precis.draft.cite_gap.coerce_covers``;
    #: ``None``/``[]`` clears it and coverage derives from cited papers.
    _REF_META_EDITABLE_KEYS: ClassVar[frozenset[str]] = frozenset(
        {"pronunciation", "draft_refresh", "covers"}
    )

    # ── link: placement + the narrow generic-link allowlist ─────────

    def link(  # type: ignore[override]
        self,
        *,
        id: str | int,
        target: str | None = None,
        mode: str = "add",
        rel: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Place or link a whole draft, or link a chunk to its provenance."""
        from precis.handlers._placement import RESERVED_PARENT_REL, place_ref

        if rel == RESERVED_PARENT_REL:
            ref = resolve_live_slug_ref(self.store, kind="draft", id=str(id).strip())
            return place_ref(
                self.store, kind="draft", ref=ref, target=target, mode=mode
            )
        if rel == "related-to":
            # The explicit removal door for a kept generated mention edge
            # (gr826807) — the edit ack's keep-hint spells this call out,
            # naming the chunk (``dc<N>``) for a chunk-grounded edge or the
            # slug for a ref-level one. Adds stay in prose: a mention the
            # autolinker resolves is the one supported add path.
            if mode != "remove":
                raise BadInput(
                    "draft link rel='related-to' supports only mode='remove' "
                    "(dropping a kept mention edge)",
                    next="name the ref in the chunk prose — the autolinker "
                    "materialises the related-to edge",
                )
            target = require_link_target("draft", target)
            src_pos = None
            if _is_draft_chunk_handle(str(id).strip()):
                handle = self._require_chunk_id(str(id).strip(), verb="link")
                chunk = self.store.drafts.get_draft_chunk(handle)
                if (
                    chunk is not None
                    and self.store.get_ref(kind="draft", id=chunk.ref_id) is not None
                ):
                    src_pos = chunk.chunk_ord
                if chunk is None or src_pos is None:
                    raise NotFound(
                        f"draft chunk {handle!r} not found",
                        next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists '
                        "live chunk handles",
                    )
                src_ref_id, ref_label = chunk.ref_id, chunk.dc
            else:
                ref = resolve_live_slug_ref(
                    self.store, kind="draft", id=str(id).strip()
                )
                src_ref_id, ref_label = ref.id, str(ref.slug or ref.id)
            n_added, n_removed, proposals = apply_link_ops(
                self.store,
                src_ref_id,
                src_pos=src_pos,
                link=None,
                unlink=target,
                rel=rel,
                hub=getattr(self, "hub", None),
            )
            return Response(
                body=format_link_tag_ack(
                    kind=self.spec.kind,
                    ref_label=ref_label,
                    n_links_added=n_added,
                    n_links_removed=n_removed,
                    n_tags_added=0,
                    n_tags_removed=0,
                    proposals=proposals,
                )
            )
        if rel == "derived-from" or rel in self._GENERIC_LINK_RELS:
            target = require_link_target("draft", target)
            validate_link_mode(mode)
            src_pos = None
            if rel == "derived-from":
                handle = self._require_chunk_id(str(id).strip(), verb="link")
                chunk = self.store.drafts.get_draft_chunk(handle)
                if (
                    chunk is not None
                    and not chunk.retired
                    and self.store.get_ref(kind="draft", id=chunk.ref_id) is not None
                ):
                    src_pos = self.store.drafts.chunk_ord_map(chunk.ref_id).get(
                        chunk.chunk_id
                    )
                if chunk is None or src_pos is None:
                    raise NotFound(
                        f"live draft chunk {handle!r} not found",
                        next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists '
                        "live chunk handles",
                    )
                src_ref_id, ref_label = chunk.ref_id, chunk.dc
            else:
                ref = resolve_live_slug_ref(
                    self.store, kind="draft", id=str(id).strip()
                )
                src_ref_id, ref_label = ref.id, str(ref.slug or ref.id)
            if rel == "draft-of" and mode == "add":
                owners = self.store.drafts.draft_owners(src_ref_id)
                if owners:
                    raise BadInput(
                        f"draft {ref_label} already has a live "
                        f"draft-of owner (todo {owners[0]}); draft-of is 1:1",
                        next=[
                            f"{render_verb('link', 'draft', id=str(ref_label), target=f'todo:{owners[0]}', rel='draft-of', mode='remove')}"
                            " then add the new owner",
                        ],
                    )
            n_added, n_removed, proposals = apply_link_ops(
                self.store,
                src_ref_id,
                src_pos=src_pos,
                link=target if mode == "add" else None,
                unlink=target if mode == "remove" else None,
                rel=rel,
                hub=getattr(self, "hub", None),
            )
            return Response(
                body=format_link_tag_ack(
                    kind=self.spec.kind,
                    ref_label=ref_label,
                    n_links_added=n_added,
                    n_links_removed=n_removed,
                    n_tags_added=0,
                    n_tags_removed=0,
                    proposals=proposals,
                )
            )
        raise BadInput(
            "draft link supports only rel='parent' (folder placement), "
            "rel='serves' (mark this draft as serving a quest), "
            "rel='draft-of' (bind/unbind the owning project todo), "
            "rel='derived-from' (record a draft chunk's provenance), or "
            "rel='related-to' with mode='remove' (drop a kept mention edge)",
            next=[
                'create {"path": "draft/link", "id": "<slug>", "target": "folder:N", "rel": "parent"}'
                " places; mode='remove' unfiles",
                'create {"path": "draft/link", "id": "<slug>", "target": "quest:N", "rel": "serves"}'
                " marks this draft as serving that quest",
                'create {"path": "draft/link", "id": "<slug>", "target": "todo:N", "rel": "draft-of", "mode": "remove"}'
                " unbinds the owner; mode='add' "
                "binds one when none is live",
                'create {"path": "draft/link", "id": "dc<N>", "target": "memory:me<N>", "rel": "derived-from"}'
                " records the chunk's provenance",
                "cross-references live in prose, not the link verb: "
                'create {"path": "draft/edit", "id": "dc<src>", "text": "…existing… [dc<target>]"}'
                " and the autolinker materialises the "
                "related-to backlink",
                'create {"path": "draft/link", "id": "dc<N>", "target": "<handle>", "rel": "related-to", "mode": "remove"}'
                " drops a kept mention edge",
            ],
        )

    # ── get ──────────────────────────────────────────────────────────

    def _parse_selector(self, s: str) -> tuple[Any, str]:
        """``<draft>~<selector>`` → ``(live draft ref, dc<N> handle)`` — the
        ONE parser behind plain ``get``, the eye ladder and
        :meth:`find_in_ref`'s ``~`` scope (gr515830: it was duplicated in
        ``find_in_ref`` and the ``~<heading>`` form had to be edited in
        both copies).

        The head resolves like a plain draft id (``dr<N>`` handle or
        slug). A ``dc<N>``/``¶<base58>`` selector must name a chunk that
        belongs to that draft; anything else resolves through
        :meth:`_chunk_of_heading` — the ONE live heading whose text
        matches (case-insensitive, gr514226). Note a *retired* chunk still
        resolves here — :meth:`find_in_ref` adds its own liveness check,
        plain get renders the tombstone.
        """
        head, _, sel = s.partition("~")
        head, sel = head.strip(), sel.strip()
        if not head:
            raise BadInput(
                f"unknown draft selector {sel!r} in id={s!r} — nothing before the '~'",
                next='get {"path": "draft/get", "id": "<slug>~dc<N>"}',
            )
        owner = resolve_live_slug_ref(self.store, kind="draft", id=head)
        if not _is_draft_chunk_handle(sel):
            return owner, self._chunk_of_heading(s, owner, sel)
        chunk = self.store.drafts.get_draft_chunk(sel)
        if chunk is None or int(chunk.ref_id) != int(owner.id):
            raise NotFound(
                f"draft chunk {sel!r} not found in draft {head!r}",
                next=f"{render_verb('get', 'draft', id=head, view='toc')} lists "
                "its live chunk handles",
            )
        return owner, sel

    def _chunk_of_selector(self, s: str) -> str:
        """``<draft>~dc<N>`` → ``dc<N>``, checking the chunk belongs to that
        draft; ``<draft>~<heading title>`` resolves to the dc<N> of the one
        live heading with that text (gr514226). Canonical
        ``kind:identifier[~selector]`` form; the one parser behind plain
        ``get`` and the eye ladder (gr495026)."""
        return self._parse_selector(s)[1]

    def _chunk_of_heading(self, s: str, owner: Any, sel: str) -> str:
        """The ``~<heading title>`` selector → the dc<N> of the ONE live
        heading whose text matches (case-insensitive). Zero hits raise
        BadInput naming ``view='toc``'s heading list; several raise
        BadInput whose options name each candidate's chunk handle, so an
        agent that typed a title never has to detour through search to
        find the dc id (gr514226)."""
        label = owner.slug or owner.id
        hits = [
            e
            for e in self.store.drafts.draft_toc(int(owner.id))
            if e.title.strip().casefold() == sel.casefold()
        ]
        if len(hits) == 1:
            return hits[0].dc
        if hits:
            raise BadInput(
                f"{len(hits)} live headings named {sel!r} in draft "
                f"{label!r} (selector in id={s!r})",
                next="address the section by its chunk handle: "
                'get {"path": "draft/get", "id": "dc<N>"}',
                options=[e.dc for e in hits[:10]],
            )
        raise BadInput(
            f"no live heading {sel!r} in draft {label!r} (selector in id={s!r})",
            next=f"{render_verb('get', 'draft', id=label, view='toc')} lists "
            "headings with their dc<N> handles",
        )

    def eye(
        self,
        *,
        id: Any = None,
        extent: Any = "fisheye",
        q: str | None = None,
        ring: Any = None,
    ) -> Response:
        """The eye ladder on a draft section. A ``dc<id>`` handle takes the
        shared path; the legacy ``¶<base58>`` anchor (which no registry
        parser decodes) renders directly, since the tree renderer resolves
        it itself. A whole draft has no eye — the shared path says so. A
        list of ids is the shared batch eye (gr659493)."""
        if isinstance(id, (list, tuple)):
            return super().eye(id=id, extent=extent, q=q, ring=ring)
        s = str(id or "").strip()
        if "~" in s and _is_draft_chunk_handle(s.partition("~")[2]) and ".." not in s:
            s = self._chunk_of_selector(s)
        if _is_draft_chunk_handle(s) and handle_registry.parse(s) is None:
            if ".." in s:
                raise BadInput(
                    f"an eye focuses one node, not a window ({s!r})",
                    next="drop the -B..A suffix, or omit extent= to read the window",
                )
            return Response(
                body=record_frame.frame_eye_read(
                    self.store, s, eye_body(self.store, s, extent, q=q, ring=ring)
                )
            )
        return super().eye(id=s or id, extent=extent, q=q, ring=ring)

    def find_in_ref(
        self,
        *,
        id: Any = None,
        q: Any = None,
        view: Any = None,
        context: Any = None,
    ) -> Response:
        """``get(id='<draft>', q='…')`` — matching passages inside a draft.

        Scans the draft's live chunks in DFS reading order (gr486840).
        ``dc<N>`` — or ``<draft>~dc<N>`` — scopes the scan to that
        section's subtree; a whole-draft id scans everything.
        """
        from precis.handlers._find_in_ref import find_preflight, find_response

        find_preflight(kind="draft", id=id, view=view, q=q)
        s = str(id).strip()
        head = s.partition("~")[0].strip()
        ref_id: int
        root_id: int | None = None
        if _is_draft_chunk_handle(head):
            # A bare dc<N>/¶<base58> id — also covers the ``dcA~dcB``
            # quirk, which scopes to the head chunk and ignores the ~part
            # (same as before; use ``<draft>~dc<N>`` to address a chunk
            # inside a draft).
            only = self.store.drafts.get_draft_chunk(head)
            if only is None or only.retired:
                raise NotFound(
                    f"draft chunk {head!r} not found",
                    next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists a '
                    "draft's live dc<id> chunk handles",
                )
            ref_id = int(only.ref_id)
            root_id = int(only.chunk_id)
        elif "~" in s:
            # ``<draft>~<dc|heading>`` — the shared selector parser
            # resolves owner + dc; here a retired chunk is refused too.
            ref, dc = self._parse_selector(s)
            only = self.store.drafts.get_draft_chunk(dc)
            if only is None or only.retired:
                raise NotFound(
                    f"draft chunk {dc!r} not found in draft {head!r}",
                    next=f"{render_verb('get', 'draft', id=head, view='toc')} lists "
                    "its live chunk handles",
                )
            ref_id = int(ref.id)
            root_id = int(only.chunk_id)
        else:
            ref = resolve_live_slug_ref(self.store, kind="draft", id=s)
            ref_id = int(ref.id)
        chunks = self.store.drafts.reading_order(ref_id)
        display = handle_registry.try_format("draft", ref_id) or str(ref_id)
        if root_id is not None:
            idx = next(
                (i for i, c in enumerate(chunks) if c.chunk_id == root_id),
                None,
            )
            if idx is None:
                raise NotFound(
                    f"draft chunk {root_id} not found",
                    next='re-list live handles first: get {"path": "draft/get", "id": "<slug>", "view": "toc"}'
                    " (the chunk may have been retired)",
                )
            base = chunks[idx]
            subtree = [base]
            for c in chunks[idx + 1 :]:
                if c.depth <= base.depth:
                    break
                subtree.append(c)
            chunks = subtree
            display = handle_registry.format_handle("draft", root_id, chunk=True)
        return find_response(
            kind="draft",
            display=display,
            chunks=chunks,
            q=str(q).strip(),
            context=context,
            ref_id=ref_id,
        )

    def get(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        view: str | None = None,
        q: str | None = None,
        targets: list[str] | None = None,
        project: str | int | None = None,
        args: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Response:
        if view == "cites":
            if (
                not isinstance(id, (str, int))
                or str(id).strip() in ("", "/")
                or "~" in str(id)
                or _is_draft_chunk_handle(str(id).strip())
                or any(value is not None for value in (q, targets, project))
            ):
                raise BadInput(
                    "view='cites' needs a single whole draft",
                    next='get {"path": "draft/get", "id": "<slug>", "view": "cites", "handles": ["fi123"]}',
                )
            ref = resolve_live_slug_ref(self.store, kind="draft", id=str(id).strip())
            return self._render_cite_counts(ref.id, args or {})
        if args and {"handles", "by_section"}.intersection(args):
            raise BadInput(
                "handles and by_section apply only to view='cites'",
                next='get {"path": "draft/get", "id": "<slug>", "view": "cites", "handles": ["fi123"]}',
            )
        if isinstance(id, list):
            return self._get_batch(id, view=view, q=q)
        # find-in-ref (gr486840): ``q`` on a concrete get is the shared
        # find, never silently dropped. Eye views keep their own ``q``.
        if q is not None and not is_eye_view(view):
            return self.find_in_ref(id=id, view=view, q=q)
        if project is not None:
            # Reverse lookup (paper-writing pipeline rung 4,
            # me689904 §Gap-analysis —
            # backlog_draft_by_project): the draft(s) bound to a project
            # todo via the ``draft-of`` link create_draft() mints.
            if id is not None:
                raise BadInput(
                    'get {"path": "draft/get"} accepts id= or project=, not both',
                    next='get {"path": "draft/get", "project": "<todo-id>"}  # OR '
                    'get {"path": "draft/get", "id": "<slug>"}',
                )
            return self._render_by_project(project)
        if id is None or (isinstance(id, str) and id.strip() in ("", "/")):
            return self._render_list()
        s = str(id).strip()
        if view is not None and _is_draft_chunk_handle(view):
            # A chunk handle in view= (gr514227 — ``id='<slug>',
            # view='dc<M>'`` died on "unknown draft view"): the handle is
            # the address — it goes in id=.
            raise BadInput(
                f"{view!r} is a chunk handle, not a draft view — the chunk goes in id=",
                next=f"{render_verb('get', 'draft', id=view)}",
            )
        if "~" in s:
            # ``dc<N>~<sel>`` — a table chunk's stable row/column/cell id
            # selector (spreadsheet-tables 1a): sel = <id> | <id>.<id> |
            # <id>..<id>. Distinct from ``<draft>~<chunk|heading>`` —
            # here the HEAD is the chunk handle.
            head, _, sel = s.partition("~")
            if _is_draft_chunk_handle(head.strip()):
                return self._render_table_select(head.strip(), sel.strip(), s)
            s = self._chunk_of_selector(s)
        if _is_draft_chunk_handle(s):
            # Turn-taking persona threads eye — render this node at a focus
            # extent (``extent=`` on the MCP door, a ladder label on
            # ``view=`` here). Exposes the composer one node at a time;
            # ``view='backfill'`` composes many.
            if is_eye_view(view):
                return self.eye(id=s, extent=view)
            if view == "backfill":  # source-backfill workspace for this section
                from precis.backfill import render_backfill

                return Response(
                    body=render_backfill(
                        self.store, self.embedder, [s, *(targets or [])]
                    )
                )
            if view == "toc":  # TOC of the subtree under this heading
                return self._render_toc(root_handle=s)
            if view == "wordcount":  # word counts for this heading's subtree
                return self._render_wordcount(root_handle=s)
            if view == "hygiene":  # hygiene report scoped to this subtree
                return self._render_hygiene(s, root_handle=s)
            if view == "review-diff":
                # Paper-writing pipeline rung 3 — the human checker's
                # approved→current diff for this one chunk.
                from precis.handlers._review_view import render_review_diff_view

                return render_review_diff_view(self.store, s)
            if view == "history":  # the chunk's chunk_events, newest first
                return self._render_history(s, args)
            if view == "proposals":  # open anchored todos carrying proposed_text
                return self._render_proposals(s)
            if view in ("toon", "table"):
                # spreadsheet-tables 1b — the id-addressed TOON grid
                # (``args={'cols','rows','where'}`` filter it); 'table' is
                # the same selection as the plain GFM render.
                return self._render_table_toon(s, view, args)
            if view == "stats":  # per-column aggregates, computed on read
                return self._render_table_stats(s)
            if view == "outline":  # outline of the subtree under this chunk
                return self._render_scoped_outline(s, args)
            if view == "render":  # execute a figure's render now (gr592765)
                return self._render_figure_check(s)
            if view is not None:
                # No silent degrade to the lone-chunk render (was the bug —
                # an unrecognized view fell through here unnoticed).
                raise BadInput(
                    f"unknown draft chunk view {view!r}",
                    next="view ∈ backfill|toc|wordcount|outline|render|"
                    "review-diff|history|proposals|stats|toon|table, or a "
                    f"focus-ladder label {'|'.join(EYE_LADDER)}",
                )
            return self._render_chunk(s)
        ref = resolve_live_slug_ref(self.store, kind="draft", id=s)
        if view == "backfill":
            # Whole-draft roll-up (Build 2 §G2): every top-level section's
            # sweep, merged by source ref — narrower per-section detail is
            # still available at get(id='dc<id>', view='backfill').
            from precis.backfill import render_backfill_draft

            return Response(body=render_backfill_draft(self.store, self.embedder, ref))
        if view == "toc":
            return self._render_toc(ref=ref)
        if view == "wordcount":
            return self._render_wordcount(ref=ref)
        if view == "log":
            from precis.handlers._event_log_render import render_event_log

            return render_event_log(self.store, ref.id)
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
            # Graph-completeness audit item 1 — draft was link-blind like
            # paper (OPEN-ITEMS.md 🕸️). Ref-level only; draft's own
            # chunk-scoped edges (if any land later) aren't rendered here.
            # args={'rel':…,'of_kind':…} narrow a hot ref's graph — the
            # unfiltered view runs to hundreds of KB (gr514335).
            # args={'limit':…,'cursor':…} page it; the footer's ``next:``
            # line carries the exact continuation (gr627629).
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
                sense="draft",
                rel=rel,
                of_kind=str(of_kind) if of_kind is not None else None,
                limit=a.get("limit"),
                cursor=a.get("cursor"),
            )
        if view == "integration":
            # Paper-writing pipeline rung 2 (me689904
            # §"The integration ledger") — a topic
            # dossier's woven-in papers (INTEGRATED) vs its topic:-tagged
            # papers with no disposition edge yet (PENDING).
            from precis.handlers._integration_view import render_integration_view

            return render_integration_view(self.store, ref)
        if view == "review":
            # Paper-writing pipeline rung 3 (me689904
            # §"Review — the memoized approval
            # ledger") — per-chunk checker status, dirty-for-human flagged.
            from precis.handlers._review_view import render_review_view

            return render_review_view(self.store, ref)
        if view == "citations":
            # The draft-citation lifecycle view — the draft's
            # paper/claim citations partitioned into to-fetch /
            # to-re-ground / to-promote / done. Purely derived (token kind
            # + paper block-count), read-only. ``args={'against':
            # '<draft>'}`` instead diffs the two drafts' inclusive
            # cited-paper sets (gr524227).
            from precis.handlers._citations_view import (
                render_citations_diff,
                render_citations_view,
            )

            against = (args or {}).get("against")
            if against is None:
                return render_citations_view(self.store, ref)
            other = resolve_live_slug_ref(
                self.store,
                kind="draft",
                id=str(against),
                next_hint='get {"path": "draft/get"} lists drafts; pass one as '
                '"against": "<slug|dr<id>>"',
            )
            return render_citations_diff(self.store, ref, other, args)
        if view == "cited-papers":
            # gr725269 — one row per cited paper: full text held,
            # retraction check state + reason codes, citing blocks and the
            # next call to check or fetch it. ``args={'only': …}`` filters;
            # ``args={'check': 'pa<id>'|'unchecked'}`` checks first.
            from precis.handlers._cited_papers_view import render_cited_papers_view

            return render_cited_papers_view(self.store, ref, args)
        if view == "cite-gap":
            # gr690331 — the classifier cite-gap: live papers/patents
            # tagged ``topic:<covered>`` that the draft doesn't cite,
            # ranked confidence × recency × corpus support, each with a
            # suggested section. ``covers`` comes from meta.covers or is
            # derived from the draft's cited papers / topic: tags.
            from precis.handlers._cite_gap_view import render_cite_gap_view

            return render_cite_gap_view(self.store, ref, args)
        if view == "hygiene":
            # gr192827 item 9 — the complete undefined-abbreviation +
            # whole-paper-cite lists, un-elided, with nothing else. The
            # outline footer (below) shows the same data truncated to 8
            # entries per list.
            return self._render_hygiene(s, ref)
        if view in ("review-diff", "history", "proposals", "stats"):
            raise BadInput(
                f"{view} targets a chunk (dc<id>), not a whole draft",
                next="point it at a chunk handle: "
                f"{render_verb('get', 'draft', id='dc123', view=str(view))}",
            )
        if view == "render":
            # gr592765 — the pre-export figure render check: every live
            # figure chunk through the same lazy pass export runs, so a
            # broken recipe surfaces here instead of inside a
            # ``draft_export`` job.
            return self._render_figures_check(ref)
        if view not in (None, "outline"):
            # 'outline' is the default render (view omitted); accept it as an
            # explicit value too — the model's intuitive guess (naming the
            # concept the error itself calls "the outline") is otherwise a
            # dead-end BadInput hit by many independent planner jobs.
            raise BadInput(
                f"unknown draft view {view!r}",
                next=(
                    "view='toc' for the heading skeleton, view='wordcount' for "
                    "per-section word counts vs targets, view='links' for the "
                    "link graph, view='raw' for the stored record, "
                    "view='log' for the ref's event trail, "
                    "view='integration' for the integration ledger "
                    "(a topic dossier only), view='review' for the approval "
                    "ledger, view='cites' for finding citation counts, "
                    "view='citations' for the citation lifecycle "
                    "(to-fetch/to-re-ground/to-promote/done), "
                    "view='cited-papers' for each cited paper's retraction "
                    "check and full-text state, "
                    "view='cite-gap' for classifier-relevant papers the "
                    "draft doesn't cite, view='hygiene' "
                    "for the full undefined-abbreviation/whole-paper-cite "
                    "lists (un-elided), view='render' for the pre-export "
                    "figure render check, or omit (or view='outline') for "
                    "the outline"
                ),
            )
        return self._render_outline(s, ref, args)

    def _get_batch(
        self, ids: list[Any], *, view: str | None, q: str | None
    ) -> Response:
        """``get(id=[...])`` — a batch read, one block per id.

        Every element takes whatever the single-id path takes (``dc<id>``
        with or without a relative suffix, ``¶<base58>``, slug, ``dr<N>``,
        bare ref id — gr514406: a list of ``dc`` ids used to be
        stringified and resolved as one draft slug → NotFound). Runs the
        kind's own ``get`` once per element, in the order given; a
        missing/deleted element degrades to a one-line block rather than
        failing the whole call (the ``NumericRefHandler._get_batch``
        convention — N ids, N answers). Sized by :data:`BATCH_ID_CAP`.
        """
        if q is not None:
            raise BadInput(
                "q= (find-in-ref) takes one draft id, not an id list",
                next='get {"path": "draft/get", "id": "<slug|dc<id>>", "q": "…"}',
            )
        if not ids:
            raise BadInput(
                "id=[] is empty",
                next='get {"path": "draft/get", "id": ["dc<id>"]}',
            )
        if len(ids) > BATCH_ID_CAP:
            raise BadInput(
                f"id=[...] takes at most {BATCH_ID_CAP} ids, got {len(ids)}",
                next=_id_batch_next("get", "draft", ids),
            )
        blocks: list[str] = []
        for pos, elem in enumerate(ids):
            if not isinstance(elem, (str, int)) or isinstance(elem, bool):
                raise BadInput(
                    f"id[{pos}] must be a draft slug, dr<N> or dc<id> "
                    f"handle, got {type(elem).__name__}",
                    next='get {"path": "draft/get", "id": ["dc<id>"]}',
                )
            try:
                blocks.append(self.get(id=elem, view=view).body)
            except NotFound:
                blocks.append(f"{elem}  not found")
        head = f"# {len(ids)} draft read(s) (batch)"
        if view is not None:
            head += f", view={view!r}"
        return Response(
            body=head + "\n\n" + "\n\n".join(blocks),
            result_count=len(ids),
        )

    # ── search: lexical / semantic over draft chunks ─────────────────

    def search(
        self,
        *,
        q: str | None = None,
        scope: str | int | None = None,
        id: str | int | None = None,
        mode: str | None = None,
        flags: str | None = None,
        headings_only: bool = False,
        tags: list[str] | None = None,
        page_size: int = 10,
        page: int = 1,
        **_kw: Any,
    ) -> Response:
        """Search draft prose. ``mode='lexical'`` is verbatim/keyword,
        ``mode='semantic'`` is by meaning, default ``hybrid`` fuses both;
        ``mode='regex'`` is a literal **grep** — ``q`` is a Python regex run
        verbatim over chunk text (find ``\\*\\*\\w+\\*\\*`` bold, ``—`` em-dashes,
        a malformed cite), with ``flags='i'``/``'s'`` opt-in. Scope: a
        ``dc<id>`` chunk handle searches the subtree under that chunk (a
        section, or just the chunk if a leaf), a draft slug searches that
        whole draft, nothing searches every draft. ``headings_only=True``
        restricts hits to section headings (a semantic TOC jump).
        ``tags=[...]`` keeps only drafts carrying every listed tag."""
        q = fold_match_all_q(q)
        if q is None or not str(q).strip():
            raise BadInput(
                'search {"t": "draft"} requires q=',
                next='search {"t": "draft", "q": "topic", "mode": "semantic"}',
            )
        q = str(q)
        # ``id='¶…'`` is accepted as a scope alias — the sigil already
        # pinned kind='draft', and an agent naturally points search at the
        # chunk it is reading.
        raw_scope = next(
            (str(c).strip() for c in (scope, id) if c is not None and str(c).strip()),
            None,
        )
        if (mode or "").strip() == "regex":
            if tags:
                raise BadInput(
                    'search {"t": "draft", "mode": "regex"} does not take tags=',
                    next="scope= a draft slug, or drop mode='regex' to filter by tags",
                )
            return self._regex_find(
                q, raw_scope, flags=flags or "", page_size=page_size, page=page
            )
        scope_ref_id: int | None = None
        chunk_ids: list[int] | None = None
        where = "all drafts"
        if raw_scope:
            if _is_draft_chunk_handle(raw_scope):
                chunk_ids = self.store.drafts.draft_subtree_chunk_ids(raw_scope)
                if not chunk_ids:
                    raise NotFound(
                        f"draft chunk {raw_scope} not found",
                        next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists '
                        "live chunk handles usable as scope=",
                    )
                root = self.store.drafts.get_draft_chunk(raw_scope)
                scope_ref_id = int(root.ref_id) if root else None
                where = f"subtree {raw_scope}"
            else:
                ref = resolve_live_slug_ref(self.store, kind="draft", id=raw_scope)
                scope_ref_id = ref.id
                where = f"draft {raw_scope!r}"
        chunk_kinds = ["heading"] if headings_only else None
        query_vec = query_vec_for(self.embedder, q, mode)
        offset = max(0, (int(page) - 1) * int(page_size))
        hits = self.store.chunks.search_chunks(
            q=q,
            query_vec=query_vec,
            mode=mode,
            kind="draft",
            tags=tags,
            scope_ref_id=scope_ref_id,
            chunk_ids=chunk_ids,
            chunk_kinds=chunk_kinds,
            limit=page_size,
            offset=offset,
            max_distance=SEMANTIC_DISTANCE_FLOOR,
        )
        # refs.title has no paging: past page 1 (or for a headings-only
        # query) the leg would only repeat page-1 title hits.
        title_pairs = (
            []
            if offset > 0 or headings_only
            else self._title_lexical_pairs(
                q,
                mode=mode,
                limit=page_size,
                scope_ref_id=scope_ref_id,
                tags=tags,
            )
        )
        return self._render_search(
            hits,
            q=q,
            where=where,
            headings_only=headings_only,
            title_pairs=title_pairs,
        )

    def _title_lexical_pairs(
        self,
        q: str,
        *,
        mode: str | None,
        limit: int,
        scope_ref_id: int | None = None,
        tags: list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
    ) -> list[tuple[Any, float]]:
        """``search_refs_lexical`` over ``refs.title`` — the lexical
        surface ``chunks.tsv`` doesn't cover (a draft's title lives on
        the ref, not in a chunk — gr537833: a title word found the draft
        only when the body happened to restate it). Runs only for modes
        that admit a lexical leg — ``'semantic'`` keeps its vector-only
        contract, ``'regex'`` is a literal grep."""
        if (mode or "hybrid").strip().lower() not in ("hybrid", "lexical"):
            return []
        pairs = self.store.search_refs_lexical(
            q=q, kind="draft", tags=tags, limit=limit
        )
        if scope_ref_id is not None:
            pairs = [(r, s) for r, s in pairs if r.id == scope_ref_id]
        if exclude_ref_ids:
            drop = set(exclude_ref_ids)
            pairs = [(r, s) for r, s in pairs if r.id not in drop]
        if include_ref_ids is not None:
            keep = set(include_ref_ids)
            pairs = [(r, s) for r, s in pairs if r.id in keep]
        return pairs

    def _render_search(
        self,
        hits: list[Any],
        *,
        q: str,
        where: str,
        headings_only: bool,
        title_pairs: list[tuple[Any, float]] | None = None,
    ) -> Response:
        noun = "heading" if headings_only else "chunk"
        title_pairs = title_pairs or []
        if not hits and not title_pairs:
            return Response(
                body=(
                    f"no draft {noun}s match {q!r} in {where}\n\n"
                    "Next: widen with mode='semantic', drop scope=, or "
                    "drop headings_only to search body text too."
                )
            )
        lines: list[str] = []
        if title_pairs:
            lines.append(
                f"# {len(title_pairs)} draft title hit(s) for {q!r} — {where}\n"
            )
            for ref, _rank in title_pairs:
                handle = handle_registry.try_format("draft", ref.id, chunk=False) or "?"
                title = " ".join((ref.title or "").split())
                if len(title) > 90:
                    title = title[:89] + "…"
                lines.append(f"draft:{ref.slug or ref.id}  {handle}  [title] {title}")
            lines.append("")
        if hits:
            lines.append(f"# {len(hits)} draft {noun} hit(s) for {q!r} — {where}\n")
            for block, ref, _score in hits:
                handle = handle_registry.format_handle("draft", block.id, chunk=True)
                draft = ref.slug or ref.id
                first = (block.text or "").strip().splitlines()[0] if block.text else ""
                if len(first) > 90:
                    first = first[:89] + "…"
                lines.append(f"draft:{draft}  {handle}  [{block.chunk_kind}] {first}")
            lines.append("")
        lines.append(
            'Next: get {"path": "draft/get", "id": "dc<chunk_id>"} to read any hit in full.'
        )
        return Response(body="\n".join(lines))

    def search_hits(
        self,
        *,
        q: str | None = None,
        page_size: int = 10,
        query_vec: list[float] | None = None,
        mode: str | None = None,
        tags: list[str] | None = None,
        exclude: list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        **_kw: Any,
    ) -> list[SearchHit]:
        """Draft chunks as ``SearchHit``\\ s for the cross-kind merge — the
        same chunk legs as ``search()`` minus the render. gr537833: the
        wildcard fan-out skipped draft entirely, so a draft an agent
        names other than by its title ('root CTO plan' vs slug
        'tech-plan') had no cross-kind reach.

        Body chunks (titles + headings live there too) plus the
        ``refs.title`` lexical leg ``chunks.tsv`` can't see — a title
        match ranks first in the stream since it's the strongest signal
        the query *names* the draft."""
        if not (q and str(q).strip()):
            return []
        q = str(q)
        if query_vec is None:
            query_vec = query_vec_for(self.embedder, q, mode)
        excluded = list(exclude_ref_ids or [])
        if exclude:
            excluded += self.store.fetch_ref_ids_by_slugs(list(exclude), kind="draft")
        excluded = sorted(set(excluded))
        triples = self.store.chunks.search_chunks(
            q=q,
            query_vec=query_vec,
            mode=mode,
            kind="draft",
            tags=tags,
            exclude_ref_ids=excluded or None,
            include_ref_ids=include_ref_ids,
            limit=page_size,
            # gr568412: the same corpus floor every other chunk-level
            # ``search_hits`` applies — without it the fan-out's RRF got
            # this kind's ``page_size`` nearest embedded chunks whatever
            # their distance.
            max_distance=SEMANTIC_DISTANCE_FLOOR,
        )
        out = block_hits_to_search_hits(
            triples,
            kind="draft",
            score_is_distance=scores_are_distances(mode, query_vec),
        )
        title_pairs = self._title_lexical_pairs(
            q,
            mode=mode,
            limit=page_size,
            tags=tags,
            exclude_ref_ids=excluded or None,
            include_ref_ids=include_ref_ids,
        )
        title_hits = ref_hits_to_search_hits(title_pairs, kind="draft")
        # A draft already surfaced by title doesn't repeat via its chunks.
        titled = {h.ref_id for h in title_hits if h.ref_id is not None}
        merged = title_hits + [h for h in out if h.ref_id not in titled]
        return merged[:page_size]

    # ── regex find (grep) + substitute (s///) ────────────────────────

    #: caps so a broad pattern can't return a wall of text
    _RX_MATCHES_PER_CHUNK: ClassVar[int] = 10
    _RX_LINE_CONTEXT: ClassVar[int] = 40  # chars of context each side of a hit
    _RX_PREVIEW_CHUNKS: ClassVar[int] = 40  # substitute dry-run sample size

    def _scope_chunks(
        self, raw_scope: str | int | None, *, allow_all: bool
    ) -> tuple[list[tuple[str, Any]], str]:
        """Resolve a find/substitute scope to ``(slug, DraftChunk)`` pairs in
        reading order, plus a human ``where`` label. Scope is the same axis as
        ``search``: a draft slug (whole draft), a ``dc<id>`` handle (the
        subtree under it — a section, or just the chunk if a leaf), or
        ``None`` (every draft, only when ``allow_all``)."""
        if not raw_scope:
            if not allow_all:
                raise BadInput(
                    "substitute needs a scope — a draft slug or a dc<id> "
                    "(no corpus-wide rewrite)",
                    next='create {"path": "draft/edit", "id": "<slug>", "sub": {"find": "<find>", "replace": "<replace>"}}',
                )
            pairs: list[tuple[str, Any]] = []
            for ref in self.store.list_refs(kind="draft", limit=10_000):
                slug = ref.slug or str(ref.id)
                pairs.extend((slug, c) for c in self.store.drafts.reading_order(ref.id))
            return pairs, "all drafts"
        raw = str(raw_scope).strip()
        if _is_draft_chunk_handle(raw):
            ids = self.store.drafts.draft_subtree_chunk_ids(raw)
            if not ids:
                raise NotFound(
                    f"draft chunk {raw} not found",
                    next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists '
                    "live chunk handles usable as scope",
                )
            root = self.store.drafts.get_draft_chunk(raw)
            if root is None:
                raise NotFound(
                    f"draft chunk {raw} not found",
                    next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists '
                    "live chunk handles usable as scope",
                )
            ref_id = int(root.ref_id)
            owner = self.store.get_ref(kind="draft", id=ref_id)
            slug = (owner.slug if owner and owner.slug else None) or str(ref_id)
            keep = set(ids)
            chunks = [
                c for c in self.store.drafts.reading_order(ref_id) if c.chunk_id in keep
            ]
            return [(slug, c) for c in chunks], f"subtree {raw}"
        ref = resolve_live_slug_ref(self.store, kind="draft", id=raw)
        slug = ref.slug or str(ref.id)
        return [
            (slug, c) for c in self.store.drafts.reading_order(ref.id)
        ], f"draft {raw!r}"

    def _regex_find(
        self,
        pattern: str,
        raw_scope: str | None,
        *,
        flags: str,
        page_size: int,
        page: int,
    ) -> Response:
        """``mode='regex'`` grep: run ``pattern`` over chunk text in scope and
        list every hit with its handle, line, and the matched span. Read-only
        — table/figure chunks are matched on their stored ``text`` (derived
        markdown, or raw LaTeX for tex-imported tables). Scope is the live
        draft only: a retired chunk never matches even though its ``dc<id>``
        still reads (gr192827 finding 8 — the read path now discloses
        retired state so a miss here is explicable)."""
        rx = draft_regex.compile_pattern(pattern, flags)
        pairs, where = self._scope_chunks(raw_scope, allow_all=True)
        hits: list[tuple[str, Any, list[draft_regex.Match]]] = []
        total = 0
        for slug, c in pairs:
            ms = draft_regex.find_in_text(rx, c.text or "")
            if ms:
                total += len(ms)
                hits.append((slug, c, ms))
        if not hits:
            return Response(
                body=(
                    f"no draft chunk matches /{pattern}/ in {where}\n\n"
                    "Next: loosen the pattern, add flags='i' (case-fold), or "
                    "widen scope (drop scope= to grep every draft)."
                )
            )
        npages = (len(hits) + page_size - 1) // page_size
        pg = max(1, min(int(page), npages))
        start = (pg - 1) * page_size
        shown = hits[start : start + page_size]
        head = f"# {total} match(es) in {len(hits)} chunk(s) for /{pattern}/ — {where}"
        if npages > 1:
            head += f"  (page {pg}/{npages})"
        lines = [head, ""]
        for slug, c, ms in shown:
            lines.append(f"draft:{slug}  {c.dc}  [{c.chunk_kind}]")
            for m in ms[: self._RX_MATCHES_PER_CHUNK]:
                lines.append(f"  L{m.line_no}:{m.col}  {self._mark_line(m)}")
            if len(ms) > self._RX_MATCHES_PER_CHUNK:
                lines.append(
                    f"  … +{len(ms) - self._RX_MATCHES_PER_CHUNK} more in this chunk"
                )
        lines.append(
            '\nNext: get {"path": "draft/get", "id": "dc<id>"} to read a hit; substitute with '
            f"{render_verb('edit', 'draft', id='<slug|dc<id>>', sub={'find': pattern, 'replace': '…'})}"
            f" (dry-run unless apply=True)."
        )
        return Response(body="\n".join(lines))

    def _mark_line(self, m: draft_regex.Match) -> str:
        """Render one match's physical line, trimmed to a window around the
        hit and wrapping the matched span in »…« so it stands out."""
        col, n, line = m.col, len(m.matched), m.line
        ctx = self._RX_LINE_CONTEXT
        lo = max(0, col - ctx)
        hi = min(len(line), col + n + ctx)
        pre = ("…" if lo > 0 else "") + line[lo:col]
        mid = line[col : col + n]
        post = line[col + n : hi] + ("…" if hi < len(line) else "")
        return f"{pre}»{mid}«{post}"

    def _parse_sub_expr(self, sub: dict[str, Any] | str) -> tuple[str, str, str]:
        """Parse a ``sub=`` param — ``{'find':…, 'replace':…, 'flags':…}`` or
        a ``s/find/replace/flags`` string — into ``(find, replace, flags)``.
        Pure parsing, no scope/chunk involved; shared by the whole-draft/
        subtree substitute (:meth:`_substitute`) and the table cell-level
        find-replace (:meth:`_edit_table`, the shipped draft-table-editing
        proposal item 1, git history)."""
        if isinstance(sub, str):
            return draft_regex.parse_sed(sub)
        if isinstance(sub, dict):
            if "find" not in sub or "replace" not in sub:
                raise BadInput(
                    "sub= needs both 'find' and 'replace' keys",
                    next="sub={'find': '\\*\\*(\\w+)\\*\\*', 'replace': '\\\\1'}  # strip bold",
                )
            find = str(sub["find"])
            replace = str(sub["replace"])
            flags = str(sub.get("flags") or "")
            return find, replace, flags
        raise BadInput(
            "sub= must be {'find':…,'replace':…} or a 's/find/replace/' string",
            next="sub={'find':'—', 'replace':', '}  or  sub='s/—/, /'",
        )

    def _substitute(
        self, scope: str | int | None, sub: dict[str, Any] | str, *, apply: bool
    ) -> Response:
        """Regex substitute (vi ``:%s/find/replace/``) across a scope's prose.
        ``sub`` is ``{'find':…, 'replace':…, 'flags':…}`` or a ``s/find/replace/``
        string. Dry-run by default (reports counts + a per-chunk before→after
        sample); ``apply=True`` rewrites each chunk via the normal edit path.

        The re-embed / keywords / links cascade that follows is
        **asynchronous** — ``edit_text`` only bumps ``content_sha``, and the
        workers re-derive on the sha mismatch. Nothing here calls the
        embedder, so a draft-wide substitution costs one UPDATE per chunk and
        does NOT fan out embed requests on the request path (gripe 244419
        diagnosed the MCP wedge as this path before reading it).

        Replacement is a Python regex template, so ``\\1`` backreferences
        resolve. Table chunks are skipped (markdown regenerated from
        ``meta.table``); figure chunks ARE substituted — their ``text`` is
        the hand-authored caption (gr240050)."""
        find, replace, flags = self._parse_sub_expr(sub)
        rx = draft_regex.compile_pattern(find, flags)
        pairs, where = self._scope_chunks(scope, allow_all=False)
        if pairs:
            # ``allow_all=False`` guarantees a single-draft scope (a slug or
            # a dc<id> subtree, never "all drafts") — every pair shares one
            # ref_id, so the first is enough to guard the whole write.
            self._refuse_if_machine_owned(int(pairs[0][1].ref_id))

        changes: list[tuple[str, Any, str, int]] = []
        total_subs = 0
        skipped: list[str] = []  # derived chunks a substitution would have hit
        for slug, c in pairs:
            old = c.text or ""
            if c.chunk_kind in draft_regex.TEXT_DERIVED_KINDS:
                if rx.search(old):
                    skipped.append(c.dc)
                continue
            new_text, n = draft_regex.sub_in_text(rx, replace, old)
            if n and new_text != old:
                changes.append((slug, c, new_text, n))
                total_subs += n

        if not changes:
            note = ""
            if skipped:
                note = (
                    f"\n\n(skipped {len(skipped)} derived table chunk(s) "
                    f"that match: {', '.join(skipped[:8])} — edit their data, not text)"
                )
            return Response(
                body=f"no substitutable matches for /{find}/ in {where}{note}"
            )

        if not apply:
            return self._sub_dryrun(
                find, replace, flags, where, changes, skipped, total_subs
            )

        # Hard dangling-ref gate over EVERY chunk before the first write —
        # a regex that mangles a handle inside a `[…]` cite must not land,
        # and must never land half-applied across the scope. A ``code``
        # chunk's payload is verbatim source (gr592769): a `[dc…]` token
        # inside it is literal text, never a reference — the same carve-out
        # put/edit(text=)/edit(find=) already apply.
        for _slug, c, new_text, _n in changes:
            if c.chunk_kind != "code":
                self._raise_on_new_dangling_refs(new_text, c.text or "")

        from precis.vendor import datasheets

        facts_budget = datasheets.FactsBudget()
        deferred = 0
        written = 0
        mention_notices: list[str] = []
        for _slug, c, new_text, _n in changes:
            # base_sha = the sha of the text this chunk was scoped against
            # (``old``, folded into ``changes`` above) — a concurrent edit
            # between scoping and this write raises BadInput instead of
            # silently clobbering it (gr176088).
            res = self.store.drafts.edit_text(
                c.dc, new_text, base_sha=content_sha(c.text or "")
            )
            if res is not None:
                # One write, one facts budget — shared across chunks so
                # the per-write cap holds over the whole substitute
                # (gr520243).
                deferred += self.sync_draft_links(
                    res.ref_id,
                    restamp_chunk_ids={res.chunk_id},
                    budget=facts_budget,
                    previous_text={c.chunk_id: c.text or ""},
                    notices_out=mention_notices,
                )
                self._attribute_touch([res.chunk_id])
                written += 1
        body = (
            f"substituted /{find}/ → /{replace}/ in {where}: "
            f"{total_subs} replacement(s) across {written} chunk(s)"
        )
        if skipped:
            body += (
                f"; skipped {len(skipped)} derived table chunk(s) "
                f"({', '.join(skipped[:8])})"
            )
        body += (
            "\n\nEach edited chunk re-embeds on the worker's next pass (not "
            "inline); the original text is kept in chunk history."
        )
        body += "".join(f"\n\n{notice}" for notice in mention_notices)
        return Response(body=_facts_deferred(body, deferred))

    def _sub_dryrun(
        self,
        find: str,
        replace: str,
        flags: str,
        where: str,
        changes: list[tuple[str, Any, str, int]],
        skipped: list[str],
        total_subs: int,
    ) -> Response:
        """Render the substitution preview: totals + a per-chunk before→after
        on the first changed line of each chunk (capped), then the copy-ready
        apply call."""
        rx = draft_regex.compile_pattern(find, flags)
        lines = [
            f"# DRY RUN — /{find}/ → /{replace}/ in {where}",
            f"{total_subs} replacement(s) across {len(changes)} chunk(s). "
            "Nothing written yet.",
            "",
        ]
        for _slug, c, _new, n in changes[: self._RX_PREVIEW_CHUNKS]:
            ms = draft_regex.find_in_text(rx, c.text or "")
            sample = ms[0].line if ms else ""
            after = rx.sub(replace, sample)
            lines.append(f"{c.dc}  [{c.chunk_kind}]  ({n}×)")
            lines.append(f"  - {sample.strip()}")
            lines.append(f"  + {after.strip()}")
        if len(changes) > self._RX_PREVIEW_CHUNKS:
            lines.append(f"… +{len(changes) - self._RX_PREVIEW_CHUNKS} more chunk(s)")
        if skipped:
            lines.append(
                f"\nskipped {len(skipped)} derived table chunk(s) that match: "
                f"{', '.join(skipped[:8])} (edit their data, not text)"
            )
        # The scope label echoes back as a copy-ready apply call.
        scope_hint = where.replace("draft ", "").replace("subtree ", "").strip("'")
        if scope_hint == "all drafts":
            scope_hint = "<slug>"
        lines.append(
            f"\nApply: {
                render_verb(
                    'edit',
                    'draft',
                    id=scope_hint,
                    sub={
                        'find': find,
                        'replace': replace,
                        **({'flags': flags} if flags else {}),
                    },
                    apply=True,
                )
            }"
        )
        return Response(body="\n".join(lines))

    # ── put: create a draft, or add a chunk ──────────────────────────

    def put(
        self,
        *,
        id: str | int | None = None,
        text: str | None = None,
        title: str | None = None,
        project: str | int | None = None,
        chunk_kind: str | None = None,
        at: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
        terms: list[Any] | None = None,
        chunks: list[Any] | None = None,
        image: str | None = None,
        mime: str | None = None,
        origin: str | None = None,
        permission: dict[str, Any] | None = None,
        table: str | dict[str, Any] | None = None,
        caption: str | None = None,
        regen: dict[str, Any] | None = None,
        columns: list[dict[str, Any]] | None = None,
        rows: list[list[Any]] | None = None,
        footer: dict[str, Any] | None = None,
        render: str | None = None,
        plots: list[str] | None = None,
        voice: str | None = None,
        lang: str | None = None,
        copy_of: str | int | None = None,
        mode: str | None = None,
        args: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Response:
        # ``mode='create'`` (the file-kind put idiom) is a no-op here —
        # the call IS a create (of a draft, or of a chunk in it), so the
        # habit transfers harmlessly (gr514408). Anything else is
        # refused with the working insert form, not a bare kwarg
        # rejection that leaves the agent guessing at ``at=``.
        if mode not in (None, "create"):
            raise BadInput(
                f'create {{"path": "draft/put"}} has no modes, got mode={mode!r}',
                next="add a chunk: "
                'create {"path": "draft/put", "id": "<slug|dc<anchor>>", '
                '"chunk_kind": "item", "text": "…", "at": {"after": "dc<id>"}} '
                "— no mode= needed",
            )
        if args is not None:
            # The cite-gap dismiss door (gr690331 §4) — put's only args=
            # use; every other args key is refused by the ARGS gate.
            conflicts = [
                k
                for k, v in {
                    "copy_of": copy_of,
                    "text": text,
                    "title": title,
                    "project": project,
                    "chunk_kind": chunk_kind,
                    "at": at,
                    "meta": meta,
                    "terms": terms,
                    "chunks": chunks,
                    "image": image,
                    "mime": mime,
                    "origin": origin,
                    "permission": permission,
                    "table": table,
                    "caption": caption,
                    "regen": regen,
                    "columns": columns,
                    "rows": rows,
                    "footer": footer,
                    "render": render,
                    "plots": plots,
                    "voice": voice,
                    "lang": lang,
                }.items()
                if v is not None
            ]
            if conflicts:
                raise BadInput(
                    f"args= (the cite-gap dismiss door) doesn't combine with "
                    f"{conflicts}",
                    next='create {"path": "draft/put", "id": "<slug>", "cite_gap_dismiss": "pa<N>", "reason": "…"}',
                )
            return self._cite_gap_dismiss(id=id, args=args)
        if copy_of is not None:
            if terms is not None:
                raise BadInput(
                    "copy_of= does not combine with terms= (a fork mints a "
                    "new draft; a terms batch writes into an existing one)",
                    next='create {"path": "draft/put", "id": "<slug>", "chunk_kind": "term", "terms": []}',
                )
            if chunks is not None:
                raise BadInput(
                    "copy_of= does not combine with chunks= (a fork mints a "
                    "new draft; a chunks batch writes into an existing one)",
                    next='create {"path": "draft/put", "id": "<slug>", "chunks": [{"text": "…"}]}',
                )
            # Draft fork/deep-copy primitive: put(kind='draft',
            # copy_of='<src-slug>', project=<todo>) deep-copies the WHOLE
            # source draft (chunks + hierarchy + links) into a NEW draft
            # bound to `project`, leaving the source untouched. `id=`, if
            # given, seeds the new slug (deduped); otherwise `<src>-copy`.
            return self._fork(copy_of, project=project, new_id=id, title=title)

        if id is None or not str(id).strip():
            raise BadInput(
                'create {"path": "draft/put"} requires id= (the draft slug)',
                next='create {"path": "draft/put", "id": "nanotrans", "title": "…", "project": "<todo-id>"}',
            )
        slug = str(id).strip()
        # A draft slug becomes a filesystem path segment at export time
        # (draft_export writes `<export-root>/<slug>/main.tex`), and the DB
        # enforces no slug format. Reject path separators / traversal segments
        # here so a slug like `../../etc/x` can never be created — defence in
        # depth behind draft_export's own containment check.
        if "/" in slug or "\\" in slug or "\x00" in slug or slug in {".", ".."}:
            raise BadInput(
                f'create {{"path": "draft/put"}} slug {slug!r} may not contain a path '
                "separator or be a '.'/'..' segment",
                next='use a plain slug, e.g. create {"path": "draft/put", "id": "nanotrans"}',
            )

        if chunks is not None and terms is not None:
            raise BadInput(
                "chunks= does not combine with terms= (terms= is the "
                "chunk_kind='term' batch; chunks= takes any kind)",
                next='create {"path": "draft/put", "id": "<slug>", "chunks": [{"text": "…", "chunk_kind": "term", "meta": {"short": "…"}}]}',
            )
        if chunks is not None and _CHUNK_HANDLE.match(slug):
            raise BadInput(
                f"chunks= takes the draft slug as id=, got the chunk handle {slug!r} "
                "(place entries with per-entry at={'after': 'dc<id>'})",
                next='create {"path": "draft/put", "id": "<slug>", "chunks": [{"text": "…", "at": {"after": "dc<id>"}}]}',
            )

        if _CHUNK_HANDLE.match(slug):
            # ``id='dc<chunk_id>'`` (or the legacy ``¶<base58>``): write
            # into that chunk's draft — the scaffold-edit idiom
            # (``id`` = any chunk inside the draft). Placement defaults
            # to just after the anchor chunk, the call's intuitive
            # meaning (gr514408: a dc id used to fall through to the
            # create-draft path and die on ``project=``). An explicit
            # ``at=`` still wins placement; the anchor then only names
            # the draft.
            anchor_handle = slug
            chunk = self.store.drafts.get_draft_chunk(slug)
            if chunk is not None:
                ref = self.store.get_ref(kind="draft", id=chunk.ref_id)
                if ref is None:
                    raise NotFound(
                        f"draft chunk {slug!r} belongs to a retired draft",
                        next='get {"path": "draft/get"} lists live drafts',
                    )
                slug = str(ref.slug or ref.id)
                if at is None:
                    at = {"after": anchor_handle}
            elif self.store.get_ref(kind="draft", id=slug) is None:
                # A pathological draft slugged ``dc<digits>`` still
                # resolves by slug below; a miss both ways means the
                # handle was the intent.
                raise NotFound(
                    f"draft chunk {slug!r} not found",
                    next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists '
                    "live chunk handles",
                )

        if chunks is not None:
            ref = resolve_live_slug_ref(self.store, kind="draft", id=slug)
            self._refuse_if_machine_owned(ref.id)
            return self._put_chunks_batch(
                slug,
                ref,
                chunks,
                chunk_kind=chunk_kind,
                at=at,
                meta=meta,
                extras={
                    "text": text,
                    "title": title,
                    "project": project,
                    "table": table,
                    "caption": caption,
                    "regen": regen,
                    "columns": columns,
                    "rows": rows,
                    "footer": footer,
                    "image": image,
                    "mime": mime,
                    "origin": origin,
                    "permission": permission,
                    "render": render,
                    "plots": plots,
                    "voice": voice,
                    "lang": lang,
                },
            )

        if terms is not None:
            ref = resolve_live_slug_ref(self.store, kind="draft", id=slug)
            self._refuse_if_machine_owned(ref.id)
            return self._put_terms_batch(
                slug,
                ref,
                terms,
                chunk_kind=chunk_kind,
                at=at,
                meta=meta,
                extras={
                    "text": text,
                    "title": title,
                    "project": project,
                    "table": table,
                    "caption": caption,
                    "regen": regen,
                    "columns": columns,
                    "rows": rows,
                    "footer": footer,
                    "image": image,
                    "mime": mime,
                    "origin": origin,
                    "permission": permission,
                    "render": render,
                    "plots": plots,
                    "voice": voice,
                    "lang": lang,
                },
            )

        if chunk_kind == "figure" and image is not None:
            ref = resolve_live_slug_ref(self.store, kind="draft", id=slug)
            self._refuse_if_machine_owned(ref.id)
            return self._add_figure(
                slug=slug,
                ref_id=ref.id,
                caption=text,
                image=image,
                mime=mime,
                origin=origin,
                permission=permission,
                at=at,
            )

        # A structure view figure: meta={'view': {...}} names the structure;
        # the image is rendered server-side at export/view time.
        if chunk_kind == "figure" and isinstance(meta, dict) and "view" in meta:
            ref = resolve_live_slug_ref(self.store, kind="draft", id=slug)
            self._refuse_if_machine_owned(ref.id)
            return self._add_view_figure(
                slug=slug,
                ref_id=ref.id,
                caption=text or caption,
                view=meta["view"],
                at=at,
            )

        # A computed figure (graph): render code + plots links, image deferred
        # to the render pass. text= is the caption.
        if chunk_kind == "figure" and (render is not None or plots is not None):
            ref = resolve_live_slug_ref(self.store, kind="draft", id=slug)
            self._refuse_if_machine_owned(ref.id)
            return self._add_graph_figure(
                slug=slug,
                ref_id=ref.id,
                caption=text or caption,
                render=render,
                plots=plots,
                at=at,
            )

        # columns=/rows=/footer= (spreadsheet-tables 2) are the split-arg
        # alternative to table={…} for a table chunk — refuse them pointed
        # at any other chunk_kind rather than dropping them.
        if chunk_kind not in (None, "table") and (
            columns is not None or rows is not None or footer is not None
        ):
            raise BadInput(
                f"columns=/rows=/footer= are table-chunk args, got "
                f"chunk_kind={chunk_kind!r}",
                next='create {"path": "draft/put", "id": "<slug>", "chunk_kind": "table", "columns": [{"name": "qty"}, {"name": "cost", "formula": "qty*price"}], "rows": [[2, 0.5]]}',
            )
        if (
            chunk_kind is not None
            or at is not None
            or (columns is not None or rows is not None or footer is not None)
        ):
            ref = resolve_live_slug_ref(self.store, kind="draft", id=slug)
            self._refuse_if_machine_owned(ref.id)
            if (
                (chunk_kind or "paragraph") == "table"
                or table is not None
                or columns is not None
                or rows is not None
                or footer is not None
            ):
                return self._put_table(
                    slug,
                    ref,
                    table=table,
                    caption=caption,
                    regen=regen,
                    at=at,
                    meta=meta,
                    text=text,
                    columns=columns,
                    rows=rows,
                    footer=footer,
                )
            if (text is None or not str(text).strip()) and not _is_separator_put(
                chunk_kind, meta
            ):
                raise BadInput(
                    "adding a draft chunk requires text=",
                    next='create {"path": "draft/put", "id": "nanotrans", "chunk_kind": "paragraph", "text": "…", "at": {"after": "dc<chunk_id>"}}',
                )
            kind = chunk_kind or "paragraph"
            text = text or ""
            self._require_known_chunk_kind(kind)
            # Per-chunk narration routing (audio export): which Kokoro voice +
            # language phonemizer speaks this chunk. Validated against the voice
            # catalogue so a typo fails loudly; merged into the chunk meta the
            # narration layer reads. Enables mixed-voice / multilingual drafts
            # (a French epigraph, a Mandarin drill) — set them per chunk.
            if voice is not None or lang is not None:
                from precis.tts import voices as _voices

                try:
                    _v, _lg = _voices.resolve(voice, lang)
                except ValueError as exc:
                    raise BadInput(
                        str(exc),
                        next='voices: get {"path": "skill/get", "id": "precis-audio-help"}',
                    ) from exc
                meta = {**(meta or {}), "voice": _v, "lang": _lg}
            # A registry ``term`` leaf (glossary / parts / components)
            # is stamped with its ``meta.registry`` family, gets its
            # insert-callout frozen if the policy is ``assign="insert"``, and
            # files under that registry's one home heading unless the caller
            # placed it explicitly.
            if kind == "term":
                meta, term_role = self._prepare_term_meta(ref.id, meta)
                if at is None:
                    at = {
                        "into": self.store.drafts.ensure_registry_heading(
                            ref.id, term_role
                        )
                    }
            # A ``code`` chunk is verbatim (gr592769): the payload lands as
            # ONE chunk (no blank-line split) and skips the dangling-handle
            # gate — a ``[dc…]`` token inside it is literal source, never
            # a reference.
            t0 = time.monotonic()
            if kind != "code":
                self._raise_on_new_dangling_refs(str(text))
            t1 = time.monotonic()
            chunks = self.store.drafts.add_chunks(
                ref_id=ref.id,
                chunk_kind=kind,
                text=str(text),
                at=at,
                meta=meta,
                split=kind != "code",
            )
            t2 = time.monotonic()
            # Scope the link re-resolve to the chunks this put wrote —
            # the unscoped sync re-resolved every chunk in the draft,
            # ~50 s median on a large draft (gr676929).
            deferred = self.sync_draft_links(
                ref.id, restamp_chunk_ids={c.chunk_id for c in chunks}
            )
            t3 = time.monotonic()
            self._attribute_touch([c.chunk_id for c in chunks])
            log.info(
                "draft.put phases slug=%s added_chunks=%d dangling_refs=%.3fs "
                "add_chunks=%.3fs sync_draft_links=%.3fs attribute_touch=%.3fs",
                slug,
                len(chunks),
                t1 - t0,
                t2 - t1,
                t3 - t2,
                time.monotonic() - t3,
            )
            # A markdown bullet block lands as a ulist/olist container +
            # item children (the shape every export reads), so report the
            # containers instead of spraying one handle per bullet — and
            # say it converted, since the caller wrote markdown.
            made = {c.chunk_id for c in chunks}
            top = [c for c in chunks if c.parent_chunk_id not in made]
            handles = " ".join(f"{c.dc}" for c in top)
            n = len(top)
            body = f"added {n} chunk{'' if n == 1 else 's'} to {slug}: {handles}"
            lists = [c for c in top if c.chunk_kind in ("ulist", "olist")]
            if lists:
                items = sum(1 for c in chunks if c.chunk_kind == "item")
                body += (
                    "\n\nmarkdown bullets → structured list: "
                    + ", ".join(f"{c.dc} [{c.chunk_kind}]" for c in lists)
                    + f" holding {items} item{'' if items == 1 else 's'}, "
                    "each individually addressable, citable and exported as a "
                    "real (nested) list. Meant a literal hyphen-led paragraph? "
                    'create {"path": "draft/edit", "id": "<dc>", "list_kind": "normal"} dissolves '
                    "it back."
                )
            # Hint the LLM about abbreviations it just wrote (skip when the
            # write *is* a term definition, or a verbatim code payload —
            # no hygiene checks inside it, gr592769). All of a new chunk's
            # text is "newly introduced", so there's no prior text to diff
            # against.
            with _write_advisories() as notices:
                if kind not in ("term", "code"):
                    body += _draft_lint.write_abbrev_hints(
                        self.store, slug, ref.id, str(text), ""
                    )
                    body += _draft_lint.citation_form_hint(str(text))
                    body += _draft_lint.whole_paper_cite_hint(self.store, str(text), "")
                    body += _draft_lint.pc_cite_claim_hub_hint(self.store, str(text))
                    body += _draft_lint.glyph_cite_hint(self.store, str(text))
                    body += _draft_lint.pin_hint(self.store, str(text))
                    body += _draft_lint.literal_cite_hint(str(text))
                    body += _draft_lint.bare_identifier_hint(str(text))
                    body += _draft_lint.temperature_form_hint(str(text))
                    body += _draft_lint.math_form_hint(str(text))
                    body += _draft_lint.house_style_hint(str(text), kind)
                    body += _draft_lint.sentence_start_hint(
                        self.store, ref.id, str(text), chunk_kind=kind
                    )
                    body += _draft_lint.bare_xref_hint(str(text))
                    body += _draft_lint.concept_label_hint(
                        self.store, slug, ref.id, str(text), "", kind
                    )
                    body += _draft_lint.caption_number_hint(str(text), kind, meta=meta)
                    for _c in chunks:
                        body += _draft_lint.title_heading_dup_hint(
                            self.store, ref.id, _c.chunk_id, _c.chunk_kind, _c.text
                        )
            body += "".join(notices)
            return Response(body=_facts_deferred(body, deferred))

        # else: create the draft
        if project is None:
            raise BadInput(
                "creating a draft requires project= (the owning project todo id)",
                next='create {"path": "draft/put", "id": "nanotrans", "title": "…", "project": "<todo-id>"}',
            )
        project_ref_id = self._resolve_project(project)
        owned = self.store.functional_conflict("draft-of", project_ref_id)
        if owned is not None:
            raise BadInput(
                f"project {project_ref_id} already has a draft — "
                "a project owns at most one",
                next=(
                    f"{render_verb('get', 'draft', project=project_ref_id)} to see it and "
                    'add chunks there, or create {"path": "draft/put", "id": "<id>", "title": "<title>", "project": "<a fresh project todo>"}'
                ),
            )
        try:
            ref, title_chunk = self.store.drafts.create_draft(
                name=slug,
                title=(title or slug).strip() or slug,
                project_ref_id=project_ref_id,
                meta=meta,
            )
        except ValueError as exc:
            if self.store.functional_conflict("draft-of", project_ref_id) is not None:
                raise BadInput(
                    f"project {project_ref_id} already has a draft — "
                    "a project owns at most one",
                    next=(
                        f"{render_verb('get', 'draft', project=project_ref_id)} to see "
                        "it and add chunks there"
                    ),
                ) from exc
            raise
        # Slice 6 (poster profiles): a draft created by an identified user
        # belongs to them — ``refs.owner_login`` is what export reads to pick
        # the owning author's default ``kind='profile'``. Unidentified
        # callers (agent fleet) leave it NULL → product default.
        from precis import profiles

        login = profiles.acting_login(self.store)
        if login:
            self.store.set_ref_owner(ref.id, login)
        return Response(
            body=(
                f"created draft '{slug}' (title heading {title_chunk.dc}); "
                f"linked draft-of project {project_ref_id}"
            )
        )

    # ── batch chunk writes (``chunks=[...]``) ──────────────────────

    _CHUNKS_SHAPE = (
        "chunks=[{'text': '…', 'chunk_kind': 'paragraph', 'meta': {…}, 'at': {…}}, …]"
    )

    def _put_chunks_batch(
        self,
        slug: str,
        ref: Ref,
        chunks: list[Any],
        *,
        chunk_kind: str | None,
        at: dict[str, Any] | None,
        meta: dict[str, Any] | None,
        extras: dict[str, Any],
    ) -> Response:
        """``put(kind='draft', id=<slug>, chunks=[...])`` — many chunks of
        any chunk kind in one transaction, all or nothing.

        Each entry is ``{'text', 'chunk_kind', 'meta', 'at'}``; verb-level
        ``chunk_kind=``/``meta=``/``at=`` are defaults an entry overrides.
        One ``store.atomic()`` wraps the loop, so the first rejected entry
        rolls everything back and names ``chunks[i]``; the link re-resolve
        and the attribution touch run once, after the loop. An ``at``
        anchor resolves against the draft as written so far, so it may
        name an earlier chunk of the draft — there is no forward reference
        inside a batch (the handles are minted by it).
        """
        conflicts = sorted(k for k, v in extras.items() if v is not None)
        if conflicts:
            raise BadInput(
                f"chunks= does not combine with "
                f"{', '.join(f'{k}=' for k in conflicts)} — per-chunk fields "
                "go inside each entry ({'text': …, 'chunk_kind': …, "
                "'meta': {…}, 'at': {…}})",
                next=f"{render_verb('put', 'draft', id='<id>', chunks=[{'text': '…', 'chunk_kind': 'paragraph', 'meta': {}, 'at': {}}])}",
            )
        entries = self._coerce_chunks(chunks)
        lines: list[str] = []
        new_chunk_ids: list[int] = []
        with self.store.atomic():
            for pos, entry in enumerate(entries):
                try:
                    kind = entry.get("chunk_kind")
                    if kind is None:
                        kind = chunk_kind if chunk_kind is not None else "paragraph"
                    self._require_known_chunk_kind(kind)
                    m = {**(meta or {}), **entry["meta"]}
                    entry_at = entry["at"] if entry["at"] is not None else at
                    self._check_chunks_at(ref.id, entry_at)
                    if kind == "term":
                        m, role = self._prepare_term_meta(ref.id, m)
                        if entry_at is None:
                            entry_at = {
                                "into": self.store.drafts.ensure_registry_heading(
                                    ref.id, role
                                )
                            }
                    text = entry["text"]
                    if kind == "figure" and "view" in m:
                        chunk, _ = self._insert_view_figure(
                            ref_id=ref.id,
                            caption=text,
                            view=m.pop("view"),
                            at=entry_at,
                            meta=m,
                        )
                        made_chunks = [chunk]
                    else:
                        if kind == "table":
                            text, m, _, _ = self._prepare_table_chunk(
                                slug,
                                table=None,
                                caption=None,
                                regen=None,
                                meta=m,
                                text=text,
                            )
                        if kind != "code":
                            self._raise_on_new_dangling_refs(text)
                        made_chunks = self.store.drafts.add_chunks(
                            ref_id=ref.id,
                            chunk_kind=kind,
                            text=text,
                            at=entry_at,
                            meta=m or None,
                            split=False,
                        )
                except PrecisError as exc:
                    exc.cause = (
                        f"chunks[{pos}]: {exc.cause} — batch of "
                        f"{len(entries)} rolled back, nothing applied"
                    )
                    exc.args = (exc.cause,)
                    raise
                new_chunk_ids.extend(c.chunk_id for c in made_chunks)
                # Structured markdown lists return their root first.
                root = made_chunks[0]
                line = f"{root.dc} ({root.chunk_kind})"
                if kind == "table":
                    # The batch door must warn like put(chunk_kind='table')
                    # when the landed grid outgrows the read budget — same
                    # silent-acceptance trap one hop over (gr794781).
                    line += _table_budget_warning(
                        root.dc, text, _chunk_display_text(root)
                    )
                lines.append(line)
        deferred = self.sync_draft_links(ref.id, restamp_chunk_ids=set(new_chunk_ids))
        self._attribute_touch(new_chunk_ids)
        head = (
            f"added {len(entries)} chunk{'' if len(entries) == 1 else 's'} to {slug}:"
        )
        return Response(body=_facts_deferred(head + "\n" + "\n".join(lines), deferred))

    def _check_chunks_at(self, ref_id: int, at: dict[str, Any] | None) -> None:
        if not at:
            return
        anchors = set(at) & {"before", "after", "into"}
        edges = set(at) & {"first", "last"}
        nxt = "use at={'after': 'dc…'} or at={'into': 'dc…', 'first': True}"
        if (
            set(at) - anchors - edges
            or len(anchors) > 1
            or len(edges) > 1
            or (edges and anchors - {"into"})
        ):
            raise BadInput(f"invalid placement at={at!r}", next=nxt)
        for edge in edges:
            if not isinstance(at[edge], bool):
                raise BadInput(f"at[{edge!r}] must be a boolean", next=nxt)
        for key in anchors:
            handle = at[key]
            if not isinstance(handle, str) or not handle.strip():
                raise BadInput(f"at[{key!r}] must be a chunk handle", next=nxt)
            anchor = self.store.drafts.get_draft_chunk(handle)
            if (
                anchor is None
                or anchor.ref_id != ref_id
                or not anchor.pos
                or (key == "into" and anchor.retired)
            ):
                raise BadInput(
                    f"at[{key!r}] anchor {handle!r} must resolve to a chunk "
                    "in this draft at this point in the batch",
                    next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists chunk handles',
                )

    def _coerce_chunks(self, chunks: list[Any]) -> list[dict[str, Any]]:
        """Normalise ``chunks=[...]`` to ``{'text', 'chunk_kind', 'meta',
        'at'}`` dicts, refusing a malformed entry up front (before the
        transaction opens) with its ``chunks[i]`` position."""
        shape = self._CHUNKS_SHAPE
        if not isinstance(chunks, list):
            raise BadInput(
                f"chunks= takes a list of entries, got {type(chunks).__name__}",
                next=f"{render_verb('put', 'draft', id='<id>', chunks=[{'text': '…', 'chunk_kind': 'paragraph', 'meta': {}, 'at': {}}])}",
            )
        if not chunks:
            raise BadInput(
                "chunks=[] is empty",
                next=f"{render_verb('put', 'draft', id='<id>', chunks=[{'text': '…', 'chunk_kind': 'paragraph', 'meta': {}, 'at': {}}])}",
            )
        if len(chunks) > BATCH_ID_CAP:
            raise BadInput(
                f"chunks=[...] takes at most {BATCH_ID_CAP} entries, got {len(chunks)}",
                next=f"split into calls of {BATCH_ID_CAP} or fewer",
            )
        out: list[dict[str, Any]] = []
        for pos, entry in enumerate(chunks):
            if not isinstance(entry, dict):
                raise BadInput(
                    f"chunks[{pos}] must be a dict, got {type(entry).__name__} "
                    "(an entry is {'text': …, 'chunk_kind': …, 'meta': {…}, "
                    "'at': {…}})",
                    next=shape,
                )
            unknown = set(entry) - {"text", "chunk_kind", "meta", "at"}
            if unknown:
                raise BadInput(
                    f"chunks[{pos}] has unknown keys {sorted(unknown)} "
                    "(an entry is {'text': …, 'chunk_kind': …, 'meta': {…}, "
                    "'at': {…}})",
                    next=shape,
                )
            text = entry.get("text")
            ck = entry.get("chunk_kind")
            if not isinstance(text, str) or (
                not text.strip()
                and not _is_separator_put(
                    ck,
                    entry.get("meta") if isinstance(entry.get("meta"), dict) else None,
                )
            ):
                raise BadInput(f"chunks[{pos}] requires a non-empty 'text'", next=shape)
            if ck is not None and not isinstance(ck, str):
                raise BadInput(
                    f"chunks[{pos}]['chunk_kind'] must be a string, "
                    f"got {type(ck).__name__}",
                    next=shape,
                )
            for key in ("meta", "at"):
                if entry.get(key) is not None and not isinstance(entry[key], dict):
                    raise BadInput(
                        f"chunks[{pos}]['{key}'] must be a dict, "
                        f"got {type(entry[key]).__name__}",
                        next=shape,
                    )
            out.append(
                {
                    "text": text,
                    "chunk_kind": ck,
                    "meta": dict(entry.get("meta") or {}),
                    "at": entry.get("at"),
                }
            )
        return out

    # ── batch term writes (``terms=[...]``) ────────────────────────

    def _put_terms_batch(
        self,
        slug: str,
        ref: Ref,
        terms: list[Any],
        *,
        chunk_kind: str | None,
        at: dict[str, Any] | None,
        meta: dict[str, Any] | None,
        extras: dict[str, Any],
    ) -> Response:
        """``put(kind='draft', id=<slug>, chunk_kind='term', terms=[...])`` —
        one call files many registry ``term`` leaves, all or nothing.

        The batch form of the singleton term write: each entry is
        ``{'text': <definition>, 'meta': {...}, 'at': {...}}`` (a bare
        string is shorthand for ``{'text': it}``), run through the same
        ``_prepare_term_meta`` → ``ensure_registry_heading`` →
        ``add_chunks`` path once per term inside ``store.atomic()``, so
        the first rejected term rolls every entry back and names its
        position. Sized by :data:`BATCH_ID_CAP` — the same 50 the
        ``id=[...]`` batches use — so a ~500-term glossary lands in a
        handful of calls. ``meta=``/``at=`` at the verb level act as
        per-batch defaults an entry's own values override.
        """
        if chunk_kind not in (None, "term"):
            raise BadInput(
                f"terms= is the batch form of chunk_kind='term', "
                f"got chunk_kind={chunk_kind!r}",
                next='create {"path": "draft/put", "id": "<id>", "chunk_kind": "term", "terms": [{"text": "…", "meta": {"short": "…"}}]}',
            )
        conflicts = sorted(k for k, v in extras.items() if v is not None)
        if conflicts:
            raise BadInput(
                f"terms= does not combine with "
                f"{', '.join(f'{k}=' for k in conflicts)} — per-term fields "
                "go inside each entry ({'text': …, 'meta': {…}, 'at': {…}})",
                next='create {"path": "draft/put", "id": "<id>", "chunk_kind": "term", "terms": [{}]}',
            )
        entries = self._coerce_terms(terms)
        lines: list[str] = []
        new_chunk_ids: list[int] = []
        with self.store.atomic():
            for pos, entry in enumerate(entries):
                label = self._term_label(entry)
                try:
                    m, role = self._prepare_term_meta(
                        ref.id, {**(meta or {}), **entry["meta"]}
                    )
                    entry_at = (
                        entry["at"]
                        or at
                        or {
                            "into": self.store.drafts.ensure_registry_heading(
                                ref.id, role
                            )
                        }
                    )
                    self._raise_on_new_dangling_refs(entry["text"])
                    chunks = self.store.drafts.add_chunks(
                        ref_id=ref.id,
                        chunk_kind="term",
                        text=entry["text"],
                        at=entry_at,
                        meta=m,
                    )
                except PrecisError as exc:
                    exc.cause = (
                        f"terms[{pos}] ({label}): {exc.cause} — batch of "
                        f"{len(entries)} rolled back, nothing applied"
                    )
                    exc.args = (exc.cause,)
                    raise
                made = {c.chunk_id for c in chunks}
                top = [c for c in chunks if c.parent_chunk_id not in made]
                new_chunk_ids.extend(c.chunk_id for c in chunks)
                lines.append(f"{' '.join(str(c.dc) for c in top)}  {label}")
        deferred = self.sync_draft_links(ref.id, restamp_chunk_ids=set(new_chunk_ids))
        self._attribute_touch(new_chunk_ids)
        head = (
            f"added {len(entries)} term{'' if len(entries) == 1 else 's'} "
            f"to '{slug}' in one transaction"
        )
        return Response(body=_facts_deferred(head + "\n" + "\n".join(lines), deferred))

    @staticmethod
    def _coerce_terms(terms: list[Any]) -> list[dict[str, Any]]:
        """Normalise ``terms=[...]`` to ``{'text', 'meta', 'at'}`` dicts.

        Shape errors are refused up front — before the transaction opens —
        and name their ``terms[i]`` position, so a malformed entry never
        depends on the write loop to be caught. A bare string entry is
        shorthand for ``{'text': it}``.
        """
        if not isinstance(terms, list):
            raise BadInput(
                "terms= takes a list of {'text': …, 'meta': {…}} entries, "
                f"got {type(terms).__name__}",
                next='create {"path": "draft/put", "id": "<id>", "chunk_kind": "term", "terms": [{"text": "…", "meta": {"short": "…"}}]}',
            )
        if not terms:
            raise BadInput(
                "terms=[] is empty",
                next='create {"path": "draft/put", "id": "<id>", "chunk_kind": "term", "terms": [{"text": "…", "meta": {"short": "…"}}]}',
            )
        if len(terms) > BATCH_ID_CAP:
            raise BadInput(
                f"terms=[...] takes at most {BATCH_ID_CAP} entries, got {len(terms)}",
                next=f"split into calls of {BATCH_ID_CAP} or fewer",
            )
        out: list[dict[str, Any]] = []
        for pos, raw in enumerate(terms):
            entry = {"text": raw} if isinstance(raw, str) else raw
            if not isinstance(entry, dict):
                raise BadInput(
                    f"terms[{pos}] must be a dict or a text string, "
                    f"got {type(raw).__name__}",
                    next="terms=[{'text': '…', 'meta': {'short': '…'}}, …]",
                )
            unknown = set(entry) - {"text", "meta", "at"}
            if unknown:
                raise BadInput(
                    f"terms[{pos}] has unknown keys {sorted(unknown)} "
                    "(an entry is {'text': …, 'meta': {…}, 'at': {…}})",
                    next="terms=[{'text': '…', 'meta': {'short': '…'}}, …]",
                )
            text = entry.get("text")
            if not isinstance(text, str) or not text.strip():
                raise BadInput(
                    f"terms[{pos}] requires a non-empty 'text'",
                    next="terms=[{'text': '…', 'meta': {'short': '…'}}, …]",
                )
            for key in ("meta", "at"):
                if entry.get(key) is not None and not isinstance(entry[key], dict):
                    raise BadInput(
                        f"terms[{pos}]['{key}'] must be a dict, "
                        f"got {type(entry[key]).__name__}",
                        next="terms=[{'text': '…', 'meta': {'short': '…'}}, …]",
                    )
            out.append(
                {
                    "text": text,
                    "meta": dict(entry.get("meta") or {}),
                    "at": entry.get("at"),
                }
            )
        return out

    @staticmethod
    def _term_label(entry: dict[str, Any]) -> str:
        """The one-line tag for a terms entry: its ``meta.short`` surface
        when it has one, else the head of the definition text."""
        short = entry["meta"].get("short")
        if isinstance(short, str) and short.strip():
            return short.strip()
        first = entry["text"].strip().splitlines()[0]
        return first[:60] + "…" if len(first) > 60 else first

    def _dedup_slug(self, candidate: str) -> str:
        """``candidate``, or ``candidate-2``/``-3``/… if a live draft
        already holds it — same "never clobber a slug" instinct as the
        rest of the kind, just applied to a machine-derived fork slug
        instead of an agent-typed one."""
        slug = candidate
        n = 2
        while self.store.get_ref(kind="draft", id=slug) is not None:
            slug = f"{candidate}-{n}"
            n += 1
        return slug

    def _cite_gap_dismiss(
        self, *, id: str | int | None, args: dict[str, Any]
    ) -> Response:
        """``args={'cite_gap_dismiss': 'pa<N>', 'reason': '…'}`` — verdict
        a cite-gap candidate as considered-and-rejected (gr690331 §4):
        writes an ``--off-topic-for→`` disposition edge paper→draft, which
        ``view='cite-gap'`` AND the dossier integration ledger's PENDING
        set both honour (same edge vocabulary, migration 0085). Idempotent
        — a second dismiss merges the new reason onto the existing edge
        (``merge_meta=True``)."""
        from precis.draft.cite_gap import DISMISS_RELATION

        slug = str(id or "").strip()
        if not slug or slug in ("", "/") or _is_draft_chunk_handle(slug):
            raise BadInput(
                "cite_gap_dismiss needs the draft's slug in id=",
                next='create {"path": "draft/put", "id": "<slug>", "cite_gap_dismiss": "pa<N>", "reason": "…"}',
            )
        ref = resolve_live_slug_ref(self.store, kind="draft", id=slug)
        self._refuse_if_machine_owned(ref.id)
        token = str(args.get("cite_gap_dismiss") or "").strip()
        m = re.fullmatch(r"(pa|pt)(\d+)", token)
        if m is None:
            raise BadInput(
                f"args.cite_gap_dismiss must be a paper/patent handle, got {token!r}",
                next='create {"path": "draft/put", "id": "<slug>", "cite_gap_dismiss": "pa<N>"}',
            )
        paper = self.store.get_ref(
            kind="paper" if m.group(1) == "pa" else "patent",
            id=int(m.group(2)),
        )
        if paper is None:
            raise NotFound(
                f"{token} not found",
                next='search {"t": "paper", "q": "…"} finds live papers',
            )
        reason = args.get("reason")
        if reason is not None and (not isinstance(reason, str) or not reason.strip()):
            raise BadInput(
                "args.reason must be a non-empty string when given",
                next="args={'cite_gap_dismiss': 'pa<N>', 'reason': 'out of scope'}",
            )
        self.store.add_link(
            src_ref_id=paper.id,
            dst_ref_id=ref.id,
            relation=DISMISS_RELATION,
            set_by="agent",
            meta={"reason": (reason or "").strip() or ".", "via": "cite_gap"},
            merge_meta=True,
        )
        why = (
            f" — {reason.strip()}" if isinstance(reason, str) and reason.strip() else ""
        )
        return Response(
            body=(
                f"dismissed {token} for {slug}: recorded "
                f"'{DISMISS_RELATION}'{why} — it stays out of "
                "view='cite-gap' and the dossier PENDING set; the edge is "
                f"removable via {render_verb('link', 'paper', id='<pa|pt>', target=str(slug), mode='remove', rel=str(DISMISS_RELATION))}"
            )
        )

    def _fork(
        self,
        copy_of: str | int,
        *,
        project: str | int | None,
        new_id: str | int | None,
        title: str | None,
    ) -> Response:
        """``put(kind='draft', copy_of='<slug>', project=<todo>)`` — deep-copy
        the WHOLE source draft (every chunk + its hierarchy + every link
        touching it) into a NEW draft bound to ``project``, via
        :meth:`~precis.store._draft_ops.DraftStore.fork_draft`. The source is
        never touched. Refuses (does not clobber) if ``project`` already owns
        a draft — unlike ``draftimport``'s re-import path, a fork never
        retires an existing draft out from under a project. ``project=`` may
        also be a fresh project TITLE (see :meth:`_resolve_or_create_project`)."""
        src_slug = str(copy_of).strip()
        if not src_slug:
            raise BadInput(
                "copy_of= must name the source draft's slug",
                next='create {"path": "draft/put", "copy_of": "<src-slug>", "project": "<todo-id>"}',
            )
        src = resolve_live_slug_ref(self.store, kind="draft", id=src_slug)
        if project is None:
            raise BadInput(
                'create {"path": "draft/put", "copy_of": "<copy_of>"} requires project= '
                "(an existing project todo id/handle, or a NEW project's title)",
                next=f"{render_verb('put', 'draft', copy_of=str(src_slug), project='<todo-id>')}",
            )
        project_ref_id = self._resolve_or_create_project(project)
        if self.store.functional_conflict("draft-of", project_ref_id) is not None:
            raise BadInput(
                f"project {project_ref_id} already has a draft — "
                "a project owns at most one",
                next=(
                    f"{render_verb('get', 'draft', project=project_ref_id)} to see it, "
                    "or pick a fresh project todo for the fork"
                ),
            )
        candidate = str(new_id).strip() if new_id else f"{src_slug}-copy"
        new_slug = self._dedup_slug(candidate)
        new_title = (title or f"{src.title} (review copy)").strip()
        new_ref = self.store.drafts.fork_draft(
            src.id, project_ref_id, new_slug=new_slug, title=new_title
        )
        return Response(
            body=(
                f"forked draft '{src_slug}' → '{new_ref.slug}' (ref {new_ref.id}); "
                f"linked draft-of project {project_ref_id}; copy-of {src_slug}"
            )
        )

    def _resolve_or_create_project(self, project: str | int) -> int:
        """``project=`` for a fork: an int or a ``'todo:N'`` string resolves
        to an EXISTING project todo, exactly like :meth:`_resolve_project`
        (and every other draft/plan ``project=`` call site) — never
        fuzzy-matched. A plain non-numeric string is a NEW project's
        **title**: mints a fresh ``meta.rotation_root=true`` project todo
        with that title.

        Reuses ``TodoHandler.put`` — the same "mint a project when the
        caller doesn't hand us one" path
        :func:`precis.draftimport.build.run_import` takes — rather than an
        ``insert_ref`` direct to the store, so the level-gradient authority
        guard (``_todo_guards.check_facets_on_create``: workers can't mint
        ``rotation_root=true``) still applies instead of being silently
        bypassed for the fork's own project-minting shortcut. The new ref's
        id is read off ``Response.ref_id`` (structured, not regex-parsed
        off the ack's ``td<id>`` handle) — a title has no uniqueness
        guarantee, but the id on this call's own ``put`` response is."""
        raw = str(project).strip()
        bare = raw[len("todo:") :] if raw.startswith("todo:") else raw
        if bare.isdigit():
            return self._resolve_project(project)
        # self.hub is set at registration; a hand-constructed handler
        # (tests) leaves it None, so fall back to a minimal hub over the
        # same store — TodoHandler only needs hub.store.
        hub = self.hub if self.hub is not None else Hub(store=self.store)
        resp: Response = hub.sibling("todo").put(text=raw, meta={"rotation_root": True})
        if resp.ref_id is None:  # pragma: no cover - defensive; contract broken
            raise BadInput(
                f'minted project {raw!r} but its create {{"path": "todo/put"}} returned no ref_id: '
                f"{resp.body!r}",
                next="a broken todo-mint contract is a server bug, not your "
                'input — file it: create {"path": "gripe/put", "text": "draft project mint returned no ref_id"}',
            )
        return resp.ref_id

    def _prepare_term_meta(
        self, ref_id: int, meta: dict[str, Any] | None
    ) -> tuple[dict[str, Any], str]:
        """Stamp a registry ``term`` leaf's ``meta`` and return ``(meta, role)``. Records the ``meta.registry`` family (defaulting to
        the glossary) so the projection + reconcile can find it, and freezes a
        consecutive ``meta.callout`` when the registry's policy is
        ``assign="insert"`` (a BOM item number, stable under later reorder)."""
        from precis.draft import registry as _reg

        m = dict(meta or {})
        role = str(m.get("registry") or _reg.DEFAULT_REGISTRY)
        m["registry"] = role
        policy = _reg.policy_for(role)
        if policy.assign == "insert" and m.get("callout") is None:
            existing = self.store.drafts.registry_callouts(ref_id, role)
            m["callout"] = _reg.next_insert_callout(existing, policy)
        return m, role

    def _add_figure(
        self,
        *,
        slug: str,
        ref_id: int,
        caption: str | None,
        image: str,
        mime: str | None,
        origin: str | None,
        permission: dict[str, Any] | None,
        at: dict[str, Any] | None,
    ) -> Response:
        """Add a figure chunk with binary payload. ``text`` is
        the caption; ``image`` is base64 bytes; ``origin`` classes the
        figure for the clearance gate; a ``third_party`` figure must carry
        a ``permission`` paper-trail."""
        if caption is None or not str(caption).strip():
            raise BadInput(
                "a figure requires text= (the caption)",
                next='create {"path": "draft/put", "id": "…", "chunk_kind": "figure", "text": "Fig 1. …", "image": "<b64>", "origin": "original"}',
            )
        org = (origin or "").strip()
        if org not in _FIGURE_ORIGINS:
            raise BadInput(
                f"figure origin= must be one of {list(_FIGURE_ORIGINS)}",
                next="origin='original' (ours) | 'own_graph' (from data) | 'third_party' (publisher permission)",
            )
        try:
            raw = base64.b64decode(str(image), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise BadInput(
                "image= must be base64-encoded image bytes",
                next="pass the raw image base64-encoded (no data: URI prefix)",
            ) from exc
        if not raw:
            raise BadInput(
                "image= decoded to empty bytes",
                next="pass the image's bytes base64-encoded in image= "
                "(e.g. image=base64.b64encode(open(path, 'rb').read()).decode())",
            )
        # The figure medium axis — an SVG blob (sniffed, or an explicit image/svg+xml from
        # a web upload) is sanitized at rest: strip script / on* / javascript:
        # so a pasted or reused SVG can't smuggle active content.
        resolved_mime = (mime or _sniff_mime(raw)).split(";", 1)[0].strip()
        if resolved_mime == "image/svg+xml":
            raw = _sanitize_svg_bytes(raw)
        fig_meta: dict[str, Any] = {}
        if org == "third_party":
            if not permission:
                raise BadInput(
                    "a third_party figure requires permission= (the publisher paper-trail)",
                    next=(
                        "permission={'publisher':'…','permission_id':'…',"
                        "'status':'granted','source_paper':'<cite-key>', …}"
                    ),
                )
            fig_meta["permission"] = permission
        chunk = self.store.drafts.add_figure(
            ref_id=ref_id,
            caption=str(caption),
            origin=org,
            image=raw,
            mime=resolved_mime,
            at=at,
            figure_meta=fig_meta,
        )
        self.sync_draft_links(ref_id)
        return Response(
            body=f"added figure {chunk.dc} [{org}] to {slug} ({len(raw)} bytes)"
            + _draft_lint.caption_number_hint(str(caption), "figure")
        )

    def _add_view_figure(
        self,
        *,
        slug: str,
        ref_id: int,
        caption: str | None,
        view: Any,
        at: dict[str, Any] | None,
    ) -> Response:
        """Add a *structure view* figure (se-view-figures §2): ``view`` is
        ``{'source': 'structure:<slug>' | 'se:<design>', 'block': <name>,
        'camera': {az/el/…}, 'style': {…}, 'refine': 0|1|2}``. An ``se:``
        source resolves, here, to the structure its ``block`` is bound to
        (``block`` may be omitted when exactly one block is bound); the recipe
        pins that structure slug and records the design/block as provenance.
        Only the recipe is stored; the stick-figure PNG is rendered through
        viz3d at export/view time (placeholder until then) and re-rendered
        when the structure's geometry changes or its slug is re-minted (a
        re-generate deletes and re-mints ``<design>-<block>``).
        ``origin='original'``."""
        chunk, prov = self._insert_view_figure(
            ref_id=ref_id, caption=caption, view=view, at=at
        )
        self.sync_draft_links(ref_id)
        self._attribute_touch([chunk.chunk_id])
        return Response(
            body=(
                f"added view figure {chunk.dc} to {slug} ({prov}); "
                "image renders on first export/view — render pending"
            )
            + _draft_lint.caption_number_hint(str(caption), "figure")
        )

    def _insert_view_figure(
        self,
        *,
        ref_id: int,
        caption: str | None,
        view: Any,
        at: dict[str, Any] | None,
        meta: dict[str, Any] | None = None,
    ) -> tuple[DraftChunk, str]:
        nxt = (
            'create {"path": "draft/put", "id": "…", "chunk_kind": "figure", "text": "Fig 1. …", "meta": {"view": {"source": "structure:<slug>", "camera": {"azimuth_deg": 30, "elevation_deg": 15}}}}'
            "  "
            "or meta={'view': {'source': 'se:<design>', 'block': '<block>'}}  "
            "or meta={'view': {'source': 'quest:<id>#frontier'}}"
        )
        if caption is None or not str(caption).strip():
            raise BadInput("a figure requires text= (the caption)", next=nxt)
        recipe, prov = self._validated_view_recipe(view, nxt=nxt)
        chunk = self.store.drafts.add_figure(
            ref_id=ref_id,
            caption=str(caption),
            origin="original",
            image=_PLACEHOLDER_PNG,  # deferred — rendered at export/view time
            mime="image/png",
            at=at,
            figure_meta={"render_pending": True},
            meta=meta,
        )
        self.store.drafts.set_render_recipe(chunk.chunk_id, recipe)
        if recipe.get("kind") == "quest_pareto":
            from precis.render.figure import resolve_quest_ref

            quest = resolve_quest_ref(self.store, recipe["source"]["handle"])
            assert quest is not None
            self.store.add_link(
                src_ref_id=ref_id,
                src_pos=self.store.drafts.chunk_ord_map(ref_id)[chunk.chunk_id],
                dst_ref_id=quest.id,
                relation="derived-from",
                set_by="agent",
            )
        if recipe.get("kind") == "pathway_profile":
            source_ref = self.store.get_ref(kind="pathway", id=recipe["source"]["slug"])
            assert source_ref is not None
            self.store.add_link(
                src_ref_id=ref_id,
                src_pos=self.store.drafts.chunk_ord_map(ref_id)[chunk.chunk_id],
                dst_ref_id=source_ref.id,
                relation="derived-from",
                set_by="agent",
            )
        return chunk, prov

    def _validated_view_recipe(
        self, view: Any, *, nxt: str
    ) -> tuple[dict[str, Any], str]:
        """Validate a view payload into its canonical
        ``meta.render`` recipe — shared by the figure put
        (:meth:`_add_view_figure`, ``meta={'view': …}``) and the recipe
        edit (:meth:`_edit_figure_recipe`, ``args={'view': …}`` /
        ``meta={'view': …}``; gr592839). ``nxt`` is the caller's
        call-shape hint for the refusals. Returns ``(recipe, provenance
        blurb)``."""
        from precis.render.figure import VIEW_MAX_ATOMS, view_recipe

        if not isinstance(view, dict):
            raise BadInput("meta['view'] must be an object", next=nxt)
        kind, _, src_slug = str(view.get("source") or "").partition(":")
        src_slug = src_slug.strip()
        if kind == "quest":
            from precis.quest.frontier import _objectives_for, pareto_axes
            from precis.render.figure import quest_recipe, resolve_quest_ref

            try:
                recipe = quest_recipe(src_slug, view)
            except ValueError as exc:
                raise BadInput(str(exc), next=nxt) from exc
            quest = resolve_quest_ref(self.store, recipe["source"]["handle"])
            if quest is None:
                raise NotFound(
                    f"quest {src_slug!r} not found",
                    next='search {"t": "quest", "q": "<topic>"} then use a live '
                    "quest handle (qu<id>)",
                )
            try:
                pareto_axes(
                    quest.meta,
                    _objectives_for(self.store, quest.id),
                    recipe["x"],
                    recipe["y"],
                )
            except ValueError as exc:
                raise BadInput(str(exc), next=nxt) from exc
            return recipe, f"quest:{src_slug}"
        if kind == "pathway":
            from precis.render.figure import pathway_recipe

            try:
                recipe = pathway_recipe(src_slug, view)
            except ValueError as exc:
                raise BadInput(str(exc), next=nxt) from exc
            if self.store.get_ref(kind="pathway", id=recipe["source"]["slug"]) is None:
                raise NotFound(
                    f"pathway {src_slug!r} not found",
                    next='search {"t": "pathway", "q": "<topic>"} then use a live slug',
                )
            return recipe, f"pathway:{src_slug}"
        if kind not in ("structure", "se") or not src_slug:
            raise BadInput(
                "meta['view']['source'] must be 'structure:<slug>', 'se:<design>', "
                "'pathway:<slug>' or 'quest:<id>#frontier'",
                next=nxt,
            )
        se_block: tuple[str, str] | None = None
        if kind == "se":
            design = src_slug
            block, src_slug = self._view_se_block(design, view.get("block"))
            se_block = (design, block)
        elif view.get("block") is not None:
            raise BadInput(
                "meta['view']['block'] applies only to an 'se:<design>' source",
                next=nxt,
            )
        sref = self.store.get_ref(kind="structure", id=src_slug)
        if sref is None:
            raise NotFound(
                f"structure {src_slug!r} not found",
                next='find a live structure slug: search {"t": "structure", "q": "<topic>"}'
                ", then meta={'view': {'source': 'structure:<slug>'}}",
            )
        try:
            recipe = view_recipe(
                src_slug,
                view.get("camera"),
                view.get("style"),
                view.get("refine", 2),
                se_block=se_block,
            )
        except ValueError as exc:
            raise BadInput(str(exc), next=nxt) from exc
        scene, _handles = self.store.structure_load(sref.id)
        if len(scene.atoms) > VIEW_MAX_ATOMS:
            raise BadInput(
                f"structure {src_slug!r} has {len(scene.atoms)} atoms; a view "
                f"figure is capped at {VIEW_MAX_ATOMS}",
                next="render a smaller structure (a fragment or sub-block)",
            )
        smeta = sref.meta or {}
        prov = f"structure:{src_slug} v{int(smeta.get('version', 0))}"
        generated = smeta.get("generated")
        if isinstance(generated, dict) and generated.get("generator"):
            prov += f", generator {generated['generator']}"
        if se_block is not None:
            prov = f"se:{se_block[0]} block {se_block[1]!r} -> {prov}"
        return recipe, prov

    def _view_se_block(self, design: str, block: Any) -> tuple[str, str]:
        """``(block, structure slug)`` for an ``se:<design>`` view source.
        ``block`` may be omitted when exactly one block of the design is bound
        to a structure. Raises ``BadInput`` naming the structure-bound blocks
        when ``block`` is ambiguous, unknown or unbound, or when the se kind
        is not installed (core reaches it only through ``Hub.sibling``)."""
        hub = self.hub if self.hub is not None else Hub(store=self.store)
        try:
            se = hub.sibling("se")
        except KeyError as exc:
            raise BadInput(
                "an 'se:<design>' view source needs the se kind, which is not "
                "installed here",
                next="use meta={'view': {'source': 'structure:<slug>'}}",
            ) from exc
        bound: dict[str, str] = se.bound_structures(design)
        names = sorted(bound)
        if not bound:
            raise BadInput(
                f"se design {design!r} has no block bound to a structure",
                next=f"{render_verb('get', 'se', id=design)} — generate or bind a block first",
            )
        if block is None:
            if len(bound) != 1:
                raise BadInput(
                    f"se design {design!r} has {len(bound)} structure-bound "
                    f"blocks; name one with meta['view']['block'] (one of {names})",
                    options=names,
                )
            block = names[0]
        if not isinstance(block, str) or block not in bound:
            raise BadInput(
                f"block {block!r} of se design {design!r} is not bound to a "
                f"structure; structure-bound blocks: {names}",
                options=names,
            )
        return block, bound[block]

    def _add_graph_figure(
        self,
        *,
        slug: str,
        ref_id: int,
        caption: str | None,
        render: str | None,
        plots: list[str] | None,
        at: dict[str, Any] | None,
    ) -> Response:
        """Add a *computed* figure — a graph: the render code goes to
        ``meta.render``, ``plots`` links the data chunks it renders, and the image
        is **deferred** (a placeholder blob until the render pass fills it).
        ``origin='own_graph'``; the caption is the face (``text``)."""
        if not render or not str(render).strip():
            raise BadInput(
                "a graph figure requires render= (the Python that draws it)",
                next=(
                    'create {"path": "draft/put", "id": "…", "chunk_kind": "figure", "render": "import matplotlib.pyplot as plt; …", "plots": ["dc<data-id>"], "text": "Fig 1. …"}'
                ),
            )
        if not plots:
            raise BadInput(
                "a graph figure requires plots=[dc<id>] — the data chunk(s) it renders",
                next="plots=['dc<table-chunk-id>']  (the table/data chunk handles)",
            )
        if caption is None or not str(caption).strip():
            raise BadInput(
                "a figure requires text= (the caption)",
                next='create {"path": "draft/put", "id": "<id>", "chunk_kind": "figure", "render": "<render>", "plots": ["dc<data-id>"], "text": "Fig 1. …"}',
            )
        targets = self._resolve_plot_targets(ref_id, slug, plots)

        chunk = self.store.drafts.add_figure(
            ref_id=ref_id,
            caption=str(caption),
            origin="own_graph",
            image=_PLACEHOLDER_PNG,  # deferred — rendered at export/view time
            mime="image/png",
            at=at,
            figure_meta={"render_pending": True},
        )
        self.store.drafts.set_render_recipe(
            chunk.chunk_id,
            {"kind": "code", "lang": "python", "src": str(render)},
        )
        n = self.store.drafts.link_figure_plots(
            chunk.chunk_id, [t.chunk_id for t in targets]
        )
        self.sync_draft_links(ref_id)
        self._attribute_touch([chunk.chunk_id])
        return Response(
            body=(
                f"added graph figure {chunk.dc} to {slug} "
                f"(plots {n} data source{'' if n == 1 else 's'}); "
                "image renders on first export/view — render pending"
            )
            + _draft_lint.caption_number_hint(str(caption), "figure")
        )

    def _resolve_plot_targets(
        self, ref_id: int, slug: str, plots: list[Any]
    ) -> list[Any]:
        """``plots=[dc<id>, …]`` resolved to live chunks of *this* draft —
        shared by the graph-figure put (:meth:`_add_graph_figure`) and the
        recipe edit (:meth:`_edit_figure_recipe`, gr592839)."""
        targets = []
        for p in plots:
            c = self.store.drafts.get_draft_chunk(str(p))
            if c is None:
                raise NotFound(
                    f"plots target {p!r} not found",
                    next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists '
                    "this draft's live chunk handles for plots=",
                )
            if int(c.ref_id) != ref_id:
                raise BadInput(
                    f"plots target {p!r} is not a chunk in draft {slug!r}",
                    next="plots= must reference data chunks in the same draft",
                )
            targets.append(c)
        return targets

    def _stamp_figure_recipe(
        self,
        handle: str,
        recipe: dict[str, Any] | None,
        *,
        origin: str | None = None,
        conn: Connection | None = None,
    ) -> None:
        """Re-arm a figure chunk for the lazy render pass after a recipe
        or ``plots=`` edit — the write :meth:`_edit_figure_recipe` shares
        for every recipe mutation. ``meta.figure.render_pending`` goes
        back on (the visible blob is stale), a ``recipe`` rewrites
        ``meta.render`` wholesale (dropping the old ``cached_key`` /
        ``failed`` / ``source_version`` stamps — same effect as
        :meth:`~precis.store._draft_ops.DraftStore.set_render_recipe`),
        and ``origin=`` re-classes ``meta.figure.origin`` when the recipe
        kind changed — a figure that stops being ``third_party`` drops
        its stale ``permission`` paper-trail with it. One meta merge via
        ``patch_chunk_meta``'s in-tx ``transform``. ``conn`` folds the
        merge into the caller's transaction — the recipe edit commits
        meta and ``plots`` edge rewrites atomically (td593639)."""

        def _tf(meta: dict[str, Any]) -> dict[str, Any]:
            fig = dict(meta.get("figure") or {})
            fig["render_pending"] = True
            if origin is not None and fig.get("origin") != origin:
                fig["origin"] = origin
                if origin != "third_party":
                    fig.pop("permission", None)
            patch: dict[str, Any] = {"figure": fig}
            if recipe is not None:
                patch["render"] = recipe
            return patch

        if conn is None:
            self.store.drafts.patch_chunk_meta(handle, transform=_tf)
        else:
            self.store.drafts._patch_chunk_meta_tx(conn, handle, None, _tf)

    def _edit_figure_recipe(
        self,
        handle: str,
        base: Any,
        *,
        view: Any = None,
        render: str | None = None,
        plots: list[Any] | None = None,
        text: str | None = None,
        find: str | None = None,
    ) -> Response:
        """In-place recipe edit on a ``figure`` chunk (gr592839) — the
        put-side ``meta={'view': …}`` and ``render=``/``plots=``
        spellings, applied to the live chunk so its ``dc<id>`` handle
        (and every cross-ref into it) survives the edit: ``view=``
        rewrites a structure-view recipe, ``render=`` a computed graph's
        Python, ``plots=`` the data chunks it plots (wholesale — the
        edge set is replaced, not appended). A rewrite drops the stamped
        ``cached_key`` and re-arms ``meta.figure.render_pending``, so
        the lazy render pass re-rasterises on next export/view. The
        ``plots`` targets are validated before any write and the recipe
        + edge rewrite commits atomically — a refused edit leaves the
        figure untouched (td593639)."""
        if view is None and render is None and plots is None:
            raise BadInput(
                "a figure recipe edit needs view=, render= or plots=",
                next='create {"path": "draft/edit", "id": "dc<id>", "render": "…", "plots": ["dc<data-id>"]}',
            )
        if base.chunk_kind != "figure":
            raise BadInput(
                f"view=/render=/plots= rewrite a figure chunk's render "
                f"recipe; {base.dc} is a {base.chunk_kind}",
                next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists the '
                "draft's figure handles; a caption rewrites with text=",
            )
        if view is not None and (render is not None or plots is not None):
            raise BadInput(
                "view= doesn't combine with render=/plots= — a structure "
                "view recipe has no code or plotted data",
                next='create {"path": "draft/edit", "id": "dc<id>", "view": {"source": "structure:<slug>"}}',
            )
        if text is not None or find is not None:
            raise BadInput(
                "a recipe edit doesn't combine with a text edit — rewrite "
                "the caption separately",
                next=f"{render_verb('edit', 'draft', id=base.dc, text='Fig 1. …')}",
            )
        if view is not None:
            recipe, prov = self._validated_view_recipe(
                view,
                nxt=(
                    'create {"path": "draft/edit", "id": "dc<id>", "view": {"source": "structure:<slug>", "camera": {"azimuth_deg": 30, "elevation_deg": 15}}}'
                    '  or "view": {"source": "se:<design>", "block": "<block>"}'
                    '  or "view": {"source": "quest:<id>#frontier"}'
                ),
            )
            with self.store.drafts.tx() as conn:
                self._stamp_figure_recipe(handle, recipe, origin="original", conn=conn)
                dropped = self.store.drafts.unlink_figure_plots(
                    base.chunk_id, conn=conn
                )
            self.sync_draft_links(int(base.ref_id))
            self._attribute_touch([base.chunk_id])
            tail = (
                ""
                if not dropped
                else f"; dropped {dropped} stale plots link{'' if dropped == 1 else 's'}"
            )
            return Response(
                body=(
                    f"updated view recipe on {base.dc} ({prov}){tail}; "
                    "image re-renders on next export/view — render pending"
                )
            )
        # graph path: render= and/or plots= on a computed figure
        bundle = self.store.drafts.figure_render_bundle(base.chunk_id)
        n_plotted = len(bundle["input_shas"]) - 1 if bundle else 0
        if render is not None and not str(render).strip():
            raise BadInput(
                "render= must be non-empty Python source (to retire the "
                "figure instead, delete the chunk)",
                next='create {"path": "draft/edit", "id": "dc<id>", "render": "import …", "plots": ["dc<data-id>"]}',
            )
        if plots is not None and render is None and bundle is None:
            raise BadInput(
                "plots= re-targets a graph's data — this figure has no "
                "render recipe yet; pass render= with it",
                next='create {"path": "draft/edit", "id": "dc<id>", "render": "import …", "plots": ["dc<data-id>"]}',
            )
        if render is not None and plots is None and n_plotted == 0:
            raise BadInput(
                "a graph figure requires plots=[dc<id>] — the data "
                "chunk(s) it renders; this figure has none yet",
                next='create {"path": "draft/edit", "id": "dc<id>", "render": "import …", "plots": ["dc<data-id>"]}',
            )
        # Resolve the plots targets BEFORE any write (td593639 — the
        # recipe used to commit first, so a missing or cross-draft
        # target surfaced its refusal after the figure was already
        # rewritten). The stamp + edge swap then land in one commit.
        targets: list[Any] | None = None
        if plots is not None:
            ref = self.store.get_ref(kind="draft", id=int(base.ref_id))
            targets = self._resolve_plot_targets(
                int(base.ref_id), str(ref.slug or ref.id) if ref else "?", plots
            )
        n_linked = 0
        with self.store.drafts.tx() as conn:
            if render is not None:
                self._stamp_figure_recipe(
                    handle,
                    {"kind": "code", "lang": "python", "src": str(render)},
                    origin="own_graph",
                    conn=conn,
                )
            if targets is not None:
                n_linked = self.store.drafts.link_figure_plots(
                    base.chunk_id,
                    [t.chunk_id for t in targets],
                    replace=True,
                    conn=conn,
                )
                if render is None:
                    self._stamp_figure_recipe(handle, None, conn=conn)
        self.sync_draft_links(int(base.ref_id))
        self._attribute_touch([base.chunk_id])
        bits = ["render recipe"] if render is not None else []
        if plots is not None:
            bits.append(f"plots {n_linked} data source{'' if n_linked == 1 else 's'}")
        return Response(
            body=(
                f"updated graph figure {base.dc} ({', '.join(bits)}); "
                "image re-renders on next export/view — render pending"
            )
        )

    # ── edit: text or move ───────────────────────────────────────────

    def _render_draft_dry_run(
        self,
        dc: str,
        old_text: str,
        new_text: str,
        *,
        mode: str,
        note: str = "",
    ) -> Response:
        """Preview a would-be text edit without writing (gr48518).

        ``mode='diff'`` (dry_run=True) → a unified diff of the chunk's
        current vs proposed text; ``mode='full'`` → the whole post-edit
        chunk text. Nothing is persisted.
        """
        if old_text == new_text:
            return Response(
                body=f"[dry-run] {dc}: no change — pre and post are identical{note}"
            )
        if mode == "full":
            head = f"[dry-run] {dc} — full post-edit text (nothing written){note}:"
            return Response(body=f"{head}\n\n{new_text}")
        diff = format_unified_diff(old_text, new_text, file_label=str(dc)).rstrip("\n")
        head = f"[dry-run] {dc} — nothing written{note}. Proposed diff:"
        return Response(body=f"{head}\n\n{diff or '(no diff)'}")

    def edit(
        self,
        *,
        id: str | int | None = None,
        text: str | None = None,
        title: str | None = None,
        find: str | None = None,
        mode: str | None = None,
        where: str | None = None,
        move: dict[str, Any] | None = None,
        style: str | None = None,
        list_kind: str | None = None,
        word_target: dict[str, Any] | None = None,
        char_target: dict[str, Any] | None = None,
        covers: list[Any] | None = None,
        base_sha: str | None = None,
        authors: list[dict[str, Any]] | str | None = None,
        not_abbrev: list[str] | str | None = None,
        is_abbrev: list[str] | str | None = None,
        sub: dict[str, Any] | str | None = None,
        apply: bool = False,
        permission: dict[str, Any] | None = None,
        origin: str | None = None,
        table: str | dict[str, Any] | None = None,
        caption: str | None = None,
        regen: dict[str, Any] | None = None,
        cell: str | dict[str, Any] | None = None,
        footer: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
        voice: str | None = None,
        lang: str | None = None,
        review: str | None = None,
        verdict: str = "approved",
        authoring: bool | str | None = None,
        language: str | None = None,
        scaffold: str | None = None,
        dry_run: bool | str = False,
        source: dict[str, Any] | None = None,
        # figure recipe edit (gr592839): args={'view': …} rewrites a
        # structure-view figure's recipe (the put-side meta={'view': …}
        # spelling, also routed below); args={'render': '…',
        # 'plots': [dc<id>, …]} rewrites a computed graph's code / data
        # edges. All in place — the dc<id> handle is kept.
        view: dict[str, Any] | None = None,
        render: str | None = None,
        plots: list[Any] | None = None,
        # spreadsheet-tables 1b — the TOON patch/replace surface and the
        # id-addressed structure ops (all chunk_kind='table' only):
        # patch='<toon>' (subset edit; mode='update'|'upsert'),
        # toon='<toon>' (full replace), base=<content hash> guards any
        # of the table writes, and add_column=/drop_column=/
        # rename_column=/move_column=/move_row=/rows=[…]+at=/drop_rows=/
        # sort= reshape the grid by stable ids. Reachable via args=.
        patch: str | None = None,
        toon: str | None = None,
        base: str | None = None,
        add_column: dict[str, Any] | None = None,
        drop_column: str | None = None,
        rename_column: Any = None,
        move_column: str | None = None,
        move_row: str | None = None,
        rows: list[Any] | None = None,
        at: Any = None,
        drop_rows: list[Any] | None = None,
        sort: str | None = None,
        **_kw: Any,
    ) -> Response:
        # ``source`` is a code/provenance-caller convenience (not documented
        # on the general edit surface): forwarded verbatim to
        # ``store.drafts.edit_text``'s ``chunk_events.source`` payload for the two
        # plain-text-mutation paths (find-replace + whole-chunk rewrite)
        # only. Lets a caller that knows *why* it's editing — e.g. the
        # grounded-authoring reviewer persona stamping
        # ``source={'authored_by': 'review:<persona>'}`` — leave that on the
        # append-only edit log, queryable per-chunk, without a new store
        # primitive or a ``chunks.meta`` write (which would collide with the
        # ``meta=`` term-attrs patch branch below).
        #
        # ``dry_run`` is advertised on the shared edit surface as "preview
        # without writing". It used to be swallowed in ``**_kw`` and the edit
        # *applied anyway* — a data-loss footgun (gr48518). It is now honored
        # for the text-mutation paths (whole-chunk rewrite + find-replace),
        # AND for every table= / cell= / find= / sub= / caption= / regen=
        # path that re-derives a table chunk's text (``_edit_table`` /
        # ``_edit_latex_table_in_place``) — a table chunk used to be blanket-
        # rejected for dry_run regardless of op, which meant a table preview
        # could never be rendered at all (gr273955 residual). A ``footer=``
        # edit previews through the op reply (the footer line before →
        # after + grid + hash), not the text diff — the footer never appears
        # in the derived markdown (gr685369). The remaining
        # structural / metadata ops (move, style, permission, voice/lang,
        # review, …) still have no diff semantics and reject the flag rather
        # than silently writing; the regex ``sub`` op addressed at a
        # non-table scope has its own apply=-gated preview.
        dry_mode = normalize_dry_run(dry_run)

        def _reject_dry_run(op: str, chunk: Any = None) -> None:
            if dry_mode is not None:
                if chunk is not None and chunk.chunk_kind == "table":
                    hint = f"for a table preview: {render_verb('edit', 'draft', id=chunk.dc, find='…', text='…', dry_run=True)}"
                else:
                    hint = 'for a text preview: create {"path": "draft/edit", "id": "dc<id>", "text": "…", "dry_run": true}'
                raise BadInput(
                    f"dry_run has no preview for the '{op}' draft op — only "
                    "text edits (whole-chunk rewrite + find-replace) render a "
                    "diff. This op writes directly; omit dry_run to apply it.",
                    next=hint,
                )

        # ``mode='replace-content'`` — replace a block's OWN content (a
        # heading's text + its direct body up to the first child heading;
        # a leaf's text) while every child subsection keeps its handle —
        # the section-level rewrite gr514338 asked for (rewriting a
        # section used to mean per-chunk edits plus separate retires).
        # Dispatched ahead of every other op branch so a stray second op
        # kwarg (find=, move=, sub=, …) is a loud refusal, never silently
        # ignored — and before ``_require_chunk_id`` since ``id=`` here
        # also takes the ``<slug>~<heading>`` selector.
        if (mode or "").strip() == "replace-content":
            return self._edit_replace_content(
                id,
                text=text,
                base_sha=base_sha,
                dry_mode=dry_mode,
                source=source,
                extras={
                    "title": title,
                    "find": find,
                    "where": where,
                    "move": move,
                    "style": style,
                    "list_kind": list_kind,
                    "word_target": word_target,
                    "char_target": char_target,
                    "authors": authors,
                    "not_abbrev": not_abbrev,
                    "is_abbrev": is_abbrev,
                    "sub": sub,
                    "apply": apply or None,
                    "permission": permission,
                    "origin": origin,
                    "table": table,
                    "caption": caption,
                    "regen": regen,
                    "cell": cell,
                    "patch": patch,
                    "toon": toon,
                    "base": base,
                    "add_column": add_column,
                    "drop_column": drop_column,
                    "rename_column": rename_column,
                    "move_column": move_column,
                    "move_row": move_row,
                    "rows": rows,
                    "at": at,
                    "drop_rows": drop_rows,
                    "sort": sort,
                    "footer": footer,
                    "meta": meta,
                    "voice": voice,
                    "lang": lang,
                    "review": review,
                    "verdict": verdict if verdict != "approved" else None,
                    "authoring": authoring,
                    "language": language,
                    "scaffold": scaffold,
                    "view": view,
                    "render": render,
                    "plots": plots,
                },
            )
        # ``title`` is a draft-level op (rename the document) — id is the slug
        # (or any handle in the draft), not a single chunk. Writes BOTH
        # ``refs.title`` and the title heading chunk (``store.drafts.set_draft_title``):
        # the heading was always editable while the ref title had no write path
        # at all, so the two could diverge — the reader showing one name and
        # every search hit / list row / link chip another.
        if title is not None:
            _reject_dry_run("title")
            ref = self._resolve_draft_any(id)
            old, synced = self.store.drafts.set_draft_title(
                ref.id, title, source={"reason": "draft-title", "actor": "draft-edit"}
            )
            note = "" if synced else " (no title heading — ref renamed only)"
            return Response(
                body=f"renamed {ref.slug or ref.id}: {old!r} → {title.strip()!r}{note}"
            )
        # ``authors`` is a draft-level op (set the byline + affiliations) —
        # id is the slug (or any handle in the draft), not a single chunk.
        # Stored on the draft ref's first-class ``authors`` column, so the
        # exporters + web reader render a byline; ROR ids on each entry
        # join to the canonical institution (https://ror.org), ORCID iDs
        # render as the linked iD mark after the name.
        if authors is not None:
            _reject_dry_run("authors")
            ref = self._resolve_draft_any(id)
            entries = to_author_dicts(authors)
            self.store.update_paper_fields(ref.id, authors=entries, source="draft-edit")
            n = len(entries)
            affil = sum(1 for e in entries if e.get("affiliation"))
            orcids = sum(1 for e in entries if e.get("orcid"))
            bits = [
                f"{count} with {what}"
                for count, what in ((affil, "affiliation"), (orcids, "ORCID"))
                if count
            ]
            note = f" ({', '.join(bits)})" if bits else ""
            return Response(
                body=f"set {n} author{'s' if n != 1 else ''} on {ref.slug or ref.id}{note}"
            )
        # ``not_abbrev`` is a draft-level op (silence the undefined-abbrev
        # hint + drop the token's inline-detected pair) — id may be the
        # slug or any ¶handle in the draft.
        if not_abbrev:
            _reject_dry_run("not_abbrev")
            tokens = [not_abbrev] if isinstance(not_abbrev, str) else list(not_abbrev)
            ref = self._resolve_draft_any(id)
            self.store.drafts.add_abbrev_ignore(ref.id, tokens)
            return Response(body=f"marked not-an-abbrev: {', '.join(tokens)}")
        # ``is_abbrev`` is the inverse — drop tokens from
        # ``meta.abbrev_ignore`` when a silenced token turns out to be a
        # real abbreviation after all (gr491597).
        if is_abbrev:
            _reject_dry_run("is_abbrev")
            tokens = [is_abbrev] if isinstance(is_abbrev, str) else list(is_abbrev)
            ref = self._resolve_draft_any(id)
            removed, absent = self.store.drafts.remove_abbrev_ignore(ref.id, tokens)
            body = f"unmarked not-an-abbrev: {', '.join(removed) or 'none'}"
            if absent:
                body += f" (not on the ignore list: {', '.join(absent)})"
            return Response(body=body)
        # ``authoring`` is a draft-level op (paper-writing pipeline rung 3e,
        # the per-document auto-author toggle) — id is the slug (or any
        # handle in the draft), not a single chunk. When on, the grounded
        # review personas (``cites``/``structure``) EDIT the draft instead of
        # only filing findings (``quest/review_fanout.py``'s
        # ``mint_review_fanout`` ORs this into its ``author`` decision).
        if authoring is not None:
            _reject_dry_run("authoring")
            ref = self._resolve_draft_any(id)
            on = _coerce_authoring(authoring)
            self.store.stamp_ref_meta(ref.id, {"authoring_enabled": on})
            return Response(
                body=f"auto-author {'ON' if on else 'OFF'} for {ref.slug or ref.id}"
            )
        # ``language`` is a draft-level op (the remainder of gr725247): the
        # document language the Word export writes into the file — it sets
        # ``w:lang`` (and ``dc:language``) from it, so Word spell-checks a
        # British-English draft in en-GB instead of flagging every
        # 'neighbouring'. Stored on the draft ref's ``meta['language']``;
        # an empty string clears it (``patch_ref_meta`` pops a None value).
        # Distinct from the chunk-level ``lang=`` narration routing (the
        # audio phonemizer), which is per-chunk and never leaves the store.
        if language is not None:
            _reject_dry_run("language")
            ref = self._resolve_draft_any(id)
            tag = _coerce_language(language)
            self.store.drafts.patch_ref_meta(
                ref.id, {"language": tag}, source={"actor": "draft-edit"}
            )
            name = ref.slug or ref.id
            if tag:
                return Response(body=f"set language on {name}: {tag}")
            return Response(body=f"cleared language on {name}")
        # ``scaffold`` is a draft-level op (paper-writing pipeline rung 4,
        # me689904 §"Document classes"): lays
        # down a genre's standard section skeleton, the
        # same table the web ``/drafts/new`` picker uses — id is the slug
        # (or any handle in the draft), not a single chunk.
        if scaffold is not None:
            _reject_dry_run("scaffold")
            sections = _SCAFFOLDS.get(scaffold)
            if sections is None:
                raise BadInput(
                    f"unknown scaffold class {scaffold!r}",
                    next=f"scaffold= one of {sorted(_SCAFFOLDS)}",
                )
            ref = self._resolve_draft_any(id)
            handles = self.store.drafts.scaffold_sections(ref.id, sections)
            new_chunks = [self.store.drafts.get_draft_chunk(h) for h in handles]
            self._attribute_touch([c.chunk_id for c in new_chunks if c is not None])
            if not handles:
                return Response(body=f"{scaffold} scaffold is empty — nothing added")
            n = len(handles)
            return Response(
                body=(
                    f"scaffolded {n} section{'' if n == 1 else 's'} on "
                    f"{ref.slug or ref.id} ({scaffold}): {' '.join(handles)}"
                )
            )
        # ``sub`` is a draft-level regex substitution (vi ``:%s/a/b/``) — id is
        # the *scope* (a slug for the whole draft, or a dc<id> for one
        # section/chunk), not a single chunk. Dry-run by default; apply=True
        # commits.
        if sub is not None:
            # sub has its own preview: apply=False (the default) is a dry run,
            # apply=True commits. dry_run= is redundant/ambiguous here.
            if dry_mode is not None:
                raise BadInput(
                    "dry_run is not used with sub= — the regex substitution op "
                    "previews by default (apply=False) and commits on apply=True.",
                    next='create {"path": "draft/edit", "id": "<scope>", "sub": {}}  # preview; '
                    "add apply=True to commit",
                )
            # A ``sub=`` addressed straight at a chunk_kind='table' chunk (not
            # a slug/subtree scope) is the regex cell-level find-replace from
            # the shipped draft-table-editing proposal (item 1, git
            # history) — fall through to
            # the normal handle/_base resolution below so the ``is_table``
            # branch routes it to ``_edit_table``. Otherwise (a slug, a
            # subtree, or a non-table chunk) keep the original multi-chunk
            # substitute, which treats 'table' as a derived kind and skips it
            # (draft_regex.TEXT_DERIVED_KINDS) — a 'figure' chunk's caption
            # substitutes normally, same as any other prose chunk.
            _sub_target = None
            if id is not None and _is_draft_chunk_handle(str(id).strip()):
                _sub_target = self.store.drafts.get_draft_chunk(str(id).strip())
            if _sub_target is None or _sub_target.chunk_kind != "table":
                return self._substitute(id, sub, apply=bool(apply))
        # ``meta=`` is overloaded, disambiguated by what ``id=`` addresses:
        # a chunk handle (``dc<id>``/``¶…``) patches a ``term`` leaf's
        # attribute bag (below, near the end of this method, unchanged);
        # a draft slug or numeric ref id here is a draft-LEVEL op that
        # patches the ref's own ``meta`` JSONB — gr345334, restoring an
        # in-place edit for ``put(kind='draft', meta={'pronunciation': …})``,
        # which was previously creation-only. Top-level key merge:
        # ``meta={'pronunciation': {...}}`` replaces the WHOLE
        # pronunciation dict; other ref.meta keys are untouched; a key set
        # to ``None`` deletes it (same convention as the term-attrs patch).
        if meta is not None and not _is_draft_chunk_handle(str(id or "").strip()):
            _reject_dry_run("meta")
            unknown = sorted(set(meta) - self._REF_META_EDITABLE_KEYS)
            if unknown:
                raise BadInput(
                    f'create {{"path": "draft/edit", "id": "<slug>", "meta": "<meta>"}} doesn\'t patch '
                    f"{unknown} at the ref level",
                    next=(
                        "ref-level meta= accepts "
                        f"{sorted(self._REF_META_EDITABLE_KEYS)} (e.g. "
                        "meta={'pronunciation': {'boxel': 'BOX-ell'}}); to "
                        "patch a TERM chunk's attribute bag instead, address "
                        'the chunk: create {"path": "draft/edit", "id": "dc<id>", "meta": {}}'
                    ),
                )
            ref = self._resolve_draft_any(id)
            meta_patch = dict(meta)
            # ``draft_refresh`` is a validated subdict MERGE (gr662152 —
            # the scanner opt-in had no edit door), not the wholesale
            # replace ``pronunciation`` takes: ``{'enabled': False}``
            # must opt out without dropping a custom ``staleness_days``.
            if "draft_refresh" in meta_patch:
                meta_patch["draft_refresh"] = _coerce_draft_refresh_meta(
                    meta_patch["draft_refresh"],
                    (ref.meta or {}).get("draft_refresh"),
                )
            if "covers" in meta_patch:
                # The cite-gap coverage declaration — validated against the
                # topic taxonomy; ``None``/``[]`` pops the key so coverage
                # derives from cited papers again.
                from precis.draft.cite_gap import coerce_covers

                meta_patch["covers"] = coerce_covers(meta_patch["covers"])
            self.store.drafts.patch_ref_meta(
                ref.id, meta_patch, source={"actor": "draft-edit"}
            )
            return Response(
                body=f"updated {ref.slug or ref.id} meta: {', '.join(sorted(meta_patch))}"
            )
        handle = self._require_chunk_id(id, verb="edit")
        # The store mutators key on the universal ``dc<id>`` handle.
        _base = self.store.drafts.get_draft_chunk(handle)
        if _base is None:
            raise NotFound(
                f"draft chunk {handle!r} not found",
                next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists live '
                "chunk handles",
            )
        self._refuse_if_machine_owned(int(_base.ref_id))
        handle = _base.dc
        # dry_run previews the text-mutation paths (find-replace / rewrite,
        # handled below) AND the table-chunk data paths (handed to
        # ``_edit_table`` just below, which renders its own diff/full
        # preview). These ops write in place and have no diff semantics at
        # all — reject rather than silently write (gr48518).
        if dry_mode is not None and (
            permission is not None
            or origin is not None
            or style is not None
            or list_kind is not None
            or word_target is not None
            or char_target is not None
            or covers is not None
            or move is not None
            or voice is not None
            or lang is not None
            or review is not None
            or view is not None
            or render is not None
            or plots is not None
        ):
            _reject_dry_run("structural", _base)
        if review is not None:
            # Review ledger (rung 3, me689904
            # §"Review — the memoized approval
            # ledger"): records that `review=` (the checker, e.g. 'human',
            # 'cites', 'flow') evaluated this chunk at its *current*
            # content_sha, with `verdict=` (free text, default 'approved').
            # Metadata-only — no re-embed, no text touched.
            #
            # `verdict='retract'` is the un-review op instead (smartdraft-
            # review-status-ui item 7): deletes the ledger row for
            # `(chunk, review)` via `Store.retract_review` rather than
            # upserting a fresh approval — the edit-door twin of the web
            # reader's `POST /drafts/{ident}/review/retract`.
            if verdict == "retract":
                existed = self.store.drafts.retract_review(_base.chunk_id, review)
                if not existed:
                    return Response(body=f"no {review} review to retract on {_base.dc}")
                return Response(body=f"retracted {review} review on {_base.dc}")
            sha = self.store.drafts.record_review(
                _base.chunk_id, review, verdict=verdict
            )
            return Response(
                body=f"recorded {review} review on {_base.dc} @ {sha[:12]}… → {verdict}"
            )
        if permission is not None or origin is not None:
            # Edit a figure's provenance — caption/bytes untouched.
            if origin is not None and origin not in _FIGURE_ORIGINS:
                raise BadInput(
                    f"figure origin= must be one of {list(_FIGURE_ORIGINS)}",
                    next="origin='original' | 'own_graph' | 'third_party'",
                )
            c = self.store.drafts.set_figure_provenance(
                handle, permission=permission, origin=origin
            )
            return Response(body=f"updated figure provenance {(c or _base).dc}")
        if style is not None:
            # Set/clear the heading's section style. Metadata-only
            # (meta.style = a skill slug) — no re-embed.
            c = self.store.drafts.set_chunk_style(handle, style or None)
            dc = (c or _base).dc
            if style:
                return Response(body=f"styled {dc} → {style}")
            return Response(body=f"cleared style on {dc}")
        if list_kind is not None:
            # Switch a ulist/olist container's kind, or dissolve it to normal
            # text (migration 0037). Structural — no text touched.
            dc = _base.dc
            self.store.drafts.set_list_kind(handle, list_kind)
            if list_kind == "normal":
                return Response(body=f"dissolved list {dc} → normal text")
            return Response(body=f"set list {dc} → {list_kind}")
        if voice is not None or lang is not None:
            # Set this chunk's narration routing (audio export): which Kokoro
            # voice + language phonemizer speaks it. Validated against the voice
            # catalogue; metadata-only (no re-embed), so it patches in place.
            from precis.tts import voices as _voices

            try:
                _v, _lg = _voices.resolve(voice, lang)
            except ValueError as exc:
                raise BadInput(
                    str(exc),
                    next='voices: get {"path": "skill/get", "id": "precis-audio-help"}',
                ) from exc
            self.store.drafts.patch_chunk_meta(handle, {"voice": _v, "lang": _lg})
            return Response(body=f"set narration on {_base.dc}: voice={_v} lang={_lg}")
        if view is not None or render is not None or plots is not None:
            # Figure recipe edit (gr592839): args={'view': …} /
            # args={'render': '…', 'plots': […]} rewrite the live figure
            # chunk's meta.render recipe + plots edges in place — the
            # dc<id> handle survives.
            return self._edit_figure_recipe(
                handle,
                _base,
                view=view,
                render=render,
                plots=plots,
                text=text,
                find=find,
            )
        if meta is not None:
            _reject_dry_run("meta", _base)
            if _base.chunk_kind == "figure" and "view" in meta:
                # The put-side spelling (gr592839): meta={'view': …} is a
                # figure's structure-view recipe, not a term-attrs patch.
                extra = sorted(set(meta) - {"view"})
                if extra:
                    raise BadInput(
                        f"on a figure chunk meta= carries only 'view' — got {extra}",
                        next='create {"path": "draft/edit", "id": "dc<id>", "view": {"source": "structure:<slug>"}}',
                    )
                return self._edit_figure_recipe(handle, _base, view=meta["view"])
            # Patch a registry ``term`` leaf's attribute bag / hover surfaces
            # in place: manufacturer / mpn / url / ordering, and the
            # short / surface_forms surfaces. Metadata-only — no re-embed.
            c = self.store.drafts.set_term_attrs(handle, meta)
            return Response(body=f"updated term attributes {c.dc}" if c else "updated")
        if char_target is not None:
            # Same shape as word_target, counted in characters (form boxes
            # that cap characters, spaces included). Arrives via args=.
            ctarget = _coerce_word_target(char_target, "char_target")
            c = self.store.drafts.set_word_target(handle, ctarget, key="char_target")
            dc = (c or _base).dc
            if ctarget:
                lo, hi = ctarget
                return Response(
                    body=(
                        f"set char target on {dc} → {lo}–{hi} characters "
                        f'(check with get {{"path": "draft/get", "view": "wordcount"}})'
                    )
                )
            return Response(body=f"cleared char target on {dc}")
        if covers is not None:
            # Set/clear the heading's cite-gap coverage declaration
            # (gr690331 §1) — meta.covers = a taxonomy slug list; ``[]``
            # clears it and the section's coverage derives from the
            # papers its subtree cites. Validated against
            # data/topics/*.yaml; heading-only, metadata-only.
            from precis.draft.cite_gap import coerce_covers

            coerced = coerce_covers(covers)
            c = self.store.drafts.set_section_covers(handle, coerced)
            dc = (c or _base).dc
            if coerced:
                return Response(body=f"set covers on {dc} → {', '.join(coerced)}")
            return Response(
                body=f"cleared covers on {dc} — coverage derives from cited papers"
            )
        if word_target is not None:
            # Set/clear a heading section's word limit (proposal writing).
            # ``word_target={'min':200,'max':400}`` sets it; ``{}`` clears.
            target = _coerce_word_target(word_target)
            c = self.store.drafts.set_word_target(handle, target)
            dc = (c or _base).dc
            if target:
                lo, hi = target
                return Response(
                    body=(
                        f"set word target on {dc} → {lo}–{hi} words "
                        f'(check with get {{"path": "draft/get", "view": "wordcount"}})'
                    )
                )
            return Response(body=f"cleared word target on {dc}")
        if move is not None:
            c = self.store.drafts.move_chunk(handle, move)
            if c is not None:
                self._attribute_touch([c.chunk_id])
            return Response(body=f"moved {(c or _base).dc}")
        is_table = _base.chunk_kind == "table"
        if (
            is_table
            or table is not None
            or regen is not None
            or footer is not None
            or patch is not None
            or toon is not None
            or base is not None
            or add_column is not None
            or drop_column is not None
            or rename_column is not None
            or move_column is not None
            or move_row is not None
            or rows is not None
            or drop_rows is not None
            or sort is not None
        ):
            return self._edit_table(
                handle,
                _base,
                table=table,
                caption=caption,
                regen=regen,
                cell=cell,
                find=find,
                text=text,
                sub=sub,
                footer=footer,
                base_sha=base_sha,
                dry_mode=dry_mode,
                mode=mode,
                patch=patch,
                toon=toon,
                base=base,
                add_column=add_column,
                drop_column=drop_column,
                rename_column=rename_column,
                move_column=move_column,
                move_row=move_row,
                rows=rows,
                at=at,
                drop_rows=drop_rows,
                sort=sort,
            )
        # ``find=`` substitutes *within* the chunk — never a wholesale
        # overwrite. Presence of ``find`` is the sole signal: the wire
        # defaults ``mode='find-replace'`` on *every* edit (tools.core),
        # so a plain ``edit(id, text=)`` rewrite also arrives with that
        # mode — gating on it would wrongly demand ``find=`` on every
        # whole-chunk rewrite. Historically ``find`` fell into ``**_kw``
        # and was dropped, so ``edit(mode='find-replace', find=, text=)``
        # clobbered the whole chunk with just ``text`` (gr48203 — a
        # data-loss footgun). Now ``find`` drives a literal substitution,
        # and a ``find`` that is absent from the chunk *refuses* the edit
        # (leaving the text untouched) instead of erasing it.
        # ``mode='insert'`` without ``find=`` has no anchor to splice next
        # to; it used to fall through to the whole-chunk rewrite below and
        # overwrite the paragraph with ``text`` (gr720455). Refuse it.
        if find is None and (mode or "").strip() == "insert":
            raise BadInput(
                "mode='insert' needs find= (the anchor text inside the chunk) "
                "plus where='before'|'after'; it never adds a new chunk. To add "
                "a paragraph next to this chunk use "
                'create {"path": "draft/put", "id": "<slug>", "chunk_kind": "paragraph", '
                '"text": "<text>", "at": {"before": "dc…"}}',
                next=(
                    f"{render_verb('edit', 'draft', id=_base.dc, mode='insert', find='anchor text', text='…', where='after')}"
                ),
            )
        if find is not None:
            if not find:
                raise BadInput(
                    "find= must be a non-empty string (the exact text to "
                    "locate within the chunk)",
                    next=(
                        f"{render_verb('edit', 'draft', id=_base.dc, find='old text', text='new text')}"
                    ),
                )
            # ``mode='insert'`` keeps the matched ``find=`` span verbatim and
            # splices ``text=`` immediately before/after it (gr334153: this
            # used to fall through to the plain find-replace path below,
            # which does ``old_text.replace(find, text)`` — silently
            # DELETING the anchor since the composed replacement was
            # ``text`` alone, not ``find`` + ``text``. A citation-bearing
            # anchor (``...unresolved [pc1][pc2].``) vanished with its
            # citations, leaving a double space.
            insert_mode = (mode or "").strip() == "insert"
            if insert_mode:
                if where not in ("before", "after"):
                    raise BadInput(
                        "mode='insert' requires where='before' or where='after'",
                        options=["before", "after"],
                        next=(
                            f"{render_verb('edit', 'draft', id=_base.dc, mode='insert', find=find, text='…', where='after')}"
                        ),
                    )
            elif where is not None:
                raise BadInput(
                    f"where= is only valid for mode='insert' (got mode={mode!r})",
                    next="drop where=, or add mode='insert'",
                )
            if text is None:
                raise BadInput(
                    "find-replace requires text=. Pass text='' to DELETE the "
                    "matched span, or text='<replacement>' to substitute it.",
                    next=(
                        f"{render_verb('edit', 'draft', id=_base.dc, find=find, text='')}"
                        "  # delete the span"
                    ),
                )
            prior = self.store.drafts.get_draft_chunk(str(handle))
            old_text = prior.text if prior else ""
            if find not in old_text:
                raise NotFound(
                    f"find= text not present in {_base.dc} — nothing replaced, "
                    "the chunk was left unchanged. Re-read the exact current text.",
                    next=f"{render_verb('get', 'draft', id=_base.dc)}",
                )
            occurrences = old_text.count(find)
            if insert_mode:
                # Plain string splicing (not regex) — the anchor is spliced
                # back in verbatim, so bracket-citation content
                # (``[pc123][pc456]``) or any regex-metacharacter text in
                # ``find=`` is never reinterpreted.
                spliced = f"{find}{text}" if where == "after" else f"{text}{find}"
                new_text = old_text.replace(find, spliced)
            else:
                new_text = old_text.replace(find, str(text))
            if dry_mode is not None:
                note = (
                    f" ({occurrences} occurrences of find= would be "
                    f"{'inserted at' if insert_mode else 'replaced'})"
                    if occurrences > 1
                    else ""
                )
                return self._render_draft_dry_run(
                    _base.dc, old_text, new_text, mode=dry_mode, note=note
                )
            if _base.chunk_kind != "code":
                self._raise_on_new_dangling_refs(new_text, old_text)
            c = self.store.drafts.edit_text(
                handle, new_text, base_sha=base_sha, source=source
            )
            if c is None:
                body = "edited"
            elif insert_mode:
                body = f"inserted {where} find= in {c.dc}"
            else:
                body = f"edited {c.dc}"
            if c is not None:
                if occurrences > 1:
                    suffix = (
                        "matched, text inserted at each" if insert_mode else "replaced"
                    )
                    body += f" ({occurrences} occurrences of find= {suffix})"
                mention_notices: list[str] = []
                self.sync_draft_links(
                    c.ref_id,
                    restamp_chunk_ids={c.chunk_id},
                    previous_text={c.chunk_id: old_text},
                    notices_out=mention_notices,
                )
                self._attribute_touch([c.chunk_id])
                with _write_advisories() as notices:
                    ref = self.store.get_ref(kind="draft", id=int(c.ref_id))
                    slug = ref.slug if ref and ref.slug else str(c.ref_id)
                    # A ``code`` chunk's text is verbatim payload — no prose
                    # lint hints inside it (gr592769).
                    if c.chunk_kind != "code":
                        body += _draft_lint.write_abbrev_hints(
                            self.store, slug, c.ref_id, new_text, old_text
                        )
                        body += _draft_lint.citation_form_hint(new_text)
                        body += _draft_lint.whole_paper_cite_hint(
                            self.store, new_text, old_text
                        )
                        body += _draft_lint.pc_cite_claim_hub_hint(self.store, new_text)
                        body += _draft_lint.glyph_cite_hint(self.store, new_text)
                        body += _draft_lint.pin_hint(self.store, new_text, old_text)
                        body += _draft_lint.literal_cite_hint(new_text)
                        body += _draft_lint.bare_identifier_hint(new_text)
                        body += _draft_lint.temperature_form_hint(new_text)
                        body += _draft_lint.math_form_hint(new_text, old_text)
                        body += _draft_lint.house_style_hint(new_text, c.chunk_kind)
                        body += _draft_lint.sentence_start_hint(
                            self.store, c.ref_id, new_text, old_text, c.chunk_kind
                        )
                        body += _draft_lint.bare_xref_hint(new_text, old_text)
                        body += _draft_lint.concept_label_hint(
                            self.store, slug, c.ref_id, new_text, old_text, c.chunk_kind
                        )
                        body += _draft_lint.caption_number_hint(new_text, c.chunk_kind)
                        body += _draft_lint.title_heading_dup_hint(
                            self.store, c.ref_id, c.chunk_id, c.chunk_kind, c.text
                        )
                        body += _draft_lint.dangling_edit_hint(
                            self.store, new_text, old_text
                        )
                body += "".join(notices)
                body += "".join(f"\n\n{notice}" for notice in mention_notices)
                body += _landed_sha_line(c.text)
            return Response(body=body)
        if text is not None:
            # Capture the prior text *before* the rewrite so the abbrev
            # hints fire only on what this edit introduced (not on
            # acronyms already living in the chunk — the MOF re-nag).
            prior = self.store.drafts.get_draft_chunk(str(handle))
            old_text = prior.text if prior else ""
            if dry_mode is not None:
                return self._render_draft_dry_run(
                    _base.dc, old_text, str(text), mode=dry_mode
                )
            if _base.chunk_kind != "code":
                self._raise_on_new_dangling_refs(str(text), old_text)
            c = self.store.drafts.edit_text(
                handle, str(text), base_sha=base_sha, source=source
            )
            body = f"edited {c.dc}" if c else "edited"
            if c is not None:
                mention_notices = []
                self.sync_draft_links(
                    c.ref_id,
                    restamp_chunk_ids={c.chunk_id},
                    previous_text={c.chunk_id: old_text},
                    notices_out=mention_notices,
                )
                self._attribute_touch([c.chunk_id])
                with _write_advisories() as notices:
                    ref = self.store.get_ref(kind="draft", id=int(c.ref_id))
                    slug = ref.slug if ref and ref.slug else str(c.ref_id)
                    # A ``code`` chunk's text is verbatim payload — no prose
                    # lint hints inside it (gr592769).
                    if c.chunk_kind != "code":
                        body += _draft_lint.write_abbrev_hints(
                            self.store, slug, c.ref_id, str(text), old_text
                        )
                        body += _draft_lint.citation_form_hint(str(text))
                        body += _draft_lint.whole_paper_cite_hint(
                            self.store, str(text), old_text
                        )
                        body += _draft_lint.pc_cite_claim_hub_hint(
                            self.store, str(text)
                        )
                        body += _draft_lint.glyph_cite_hint(self.store, str(text))
                        body += _draft_lint.pin_hint(self.store, str(text), old_text)
                        body += _draft_lint.literal_cite_hint(str(text))
                        body += _draft_lint.bare_identifier_hint(str(text))
                        body += _draft_lint.temperature_form_hint(str(text))
                        body += _draft_lint.math_form_hint(str(text), old_text)
                        body += _draft_lint.sentence_start_hint(
                            self.store, c.ref_id, str(text), old_text, c.chunk_kind
                        )
                        body += _draft_lint.bare_xref_hint(str(text), old_text)
                        body += _draft_lint.concept_label_hint(
                            self.store,
                            slug,
                            c.ref_id,
                            str(text),
                            old_text,
                            c.chunk_kind,
                        )
                        body += _draft_lint.caption_number_hint(str(text), c.chunk_kind)
                        body += _draft_lint.title_heading_dup_hint(
                            self.store, c.ref_id, c.chunk_id, c.chunk_kind, c.text
                        )
                        body += _draft_lint.dangling_edit_hint(
                            self.store, str(text), old_text
                        )
                body += "".join(notices)
                body += "".join(f"\n\n{notice}" for notice in mention_notices)
                body += _landed_sha_line(c.text)
            return Response(body=body)
        raise BadInput(
            'create {"path": "draft/edit"} requires text= (rewrite), move= (reorder/reparent), '
            "style= (set a heading's section style), word_target= (set a heading's "
            "word limit), authors= (set the byline + affiliations), sub= (regex "
            "substitute across a draft/section), not_abbrev= (silence the "
            "abbrev hint), or is_abbrev= (un-silence it)",
            next='create {"path": "draft/edit", "id": "dc<chunk_id>", "text": "…"}',
        )

    def _edit_replace_content(
        self,
        id: str | int | None,
        *,
        text: str | None,
        base_sha: str | None,
        dry_mode: str | None,
        source: dict[str, Any] | None,
        extras: dict[str, Any],
    ) -> Response:
        """``edit(mode='replace-content')`` — rewrite a block's own
        content, keep its child subsections (gr514338).

        ``id`` is the block: a ``dc<id>``/``¶<base58>`` chunk handle, or
        the ``<slug>~<heading>``/``<slug>~dc<N>`` selector (a shared
        get-side convenience — :meth:`_parse_selector` resolves it and
        refuses an ambiguous heading with ``options=``). ``text`` is the
        replacement markdown; ``base_sha`` is the span sha (``span-sha:``
        on a heading's read, ``sha:`` on a leaf's) — the whole replaced
        span is guarded at once, so an edit landing mid-section can't be
        clobbered silently. Every other edit kwarg is refused: this op
        composes with nothing.
        """
        bad = sorted(k for k, v in extras.items() if v is not None)
        if bad:
            raise BadInput(
                f"mode='replace-content' takes only id=, text= and "
                f"base_sha= — unexpected kwarg(s): "
                f"{', '.join(f'{k}=' for k in bad)}",
                next='create {"path": "draft/edit", "id": "dc<id>", "mode": "replace-content", "text": "…"}',
            )
        s = str(id or "").strip()
        if "~" in s:
            addr = self._chunk_of_selector(s)
        elif _is_draft_chunk_handle(s):
            addr = s
        else:
            raise BadInput(
                f"mode='replace-content' targets one block — id='dc<chunk_id>'"
                f" or '<slug>~<heading>', got {s!r}",
                next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists live '
                "heading handles",
            )
        chunk = self.store.drafts.get_draft_chunk(addr)
        if chunk is None or chunk.retired:
            raise NotFound(
                f"draft chunk {addr!r} not found",
                next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists live '
                "chunk handles",
            )
        self._refuse_if_machine_owned(int(chunk.ref_id))
        if chunk.chunk_kind == "table":
            raise BadInput(
                f"{chunk.dc} is a table chunk — its text re-derives from "
                "meta.table and is never hand-edited",
                next=f"{render_verb('edit', 'draft', id=chunk.dc, table={})} "
                "— or cell=/find= for field edits",
            )
        if text is None or not str(text).strip():
            raise BadInput(
                "mode='replace-content' requires text= (the replacement markdown)",
                next=f"{render_verb('edit', 'draft', id=chunk.dc, mode='replace-content', text='…')}",
            )
        new_raw = str(text)
        own = self.store.drafts.block_own_chunks(chunk)
        old_text = "\n\n".join(c.text or "" for c in own)
        self._raise_on_new_dangling_refs(new_raw)
        if dry_mode is not None:
            # The store op's dry_run runs the write path's refusals
            # (registry home, stale base_sha, non-prose span) against the
            # locked rows and writes nothing.
            self.store.drafts.replace_block_content(
                chunk.dc,
                new_raw,
                base_sha=base_sha,
                source=source,
                dry_run=True,
            )
            shown = new_raw
            if chunk.chunk_kind == "heading":
                # A heading block diffs as the ATX line the reader sees;
                # when the replacement carries no heading line of its
                # own the kept heading is context, not a deletion.
                own_head = own[0].text or ""
                old_shown = f"# {own_head}" + (
                    "\n\n" + "\n\n".join(c.text or "" for c in own[1:])
                    if len(own) > 1
                    else ""
                )
                if not _HEADING_LINE_RE.match(new_raw.partition("\n")[0]):
                    shown = f"# {own_head}\n\n{new_raw}"
            else:
                old_shown = old_text
            return self._render_draft_dry_run(chunk.dc, old_shown, shown, mode=dry_mode)
        previous_text = {c.chunk_id: c.text or "" for c in own}
        if len(own) > 1:
            # The replacement also retires the body chunks' children
            # (for example, list items). Reading order visits parents first.
            replaced_body = {c.chunk_id for c in own[1:]}
            for child in self.store.drafts.reading_order(chunk.ref_id):
                if child.parent_chunk_id in replaced_body:
                    replaced_body.add(child.chunk_id)
                    previous_text[child.chunk_id] = child.text or ""
        block, n_retired, inserted, span_sha = self.store.drafts.replace_block_content(
            chunk.dc, new_raw, base_sha=base_sha, source=source
        )
        mention_notices: list[str] = []
        changed_ids = {block.chunk_id, *(c.chunk_id for c in inserted)}
        self.sync_draft_links(
            int(block.ref_id),
            restamp_chunk_ids=changed_ids,
            previous_text=previous_text,
            notices_out=mention_notices,
        )
        self._attribute_touch([block.chunk_id, *(c.chunk_id for c in inserted)])
        made = {c.chunk_id for c in inserted}
        top = [c for c in inserted if c.parent_chunk_id not in made]
        body = f"replaced {block.dc} [{block.chunk_kind}] own content"
        if block.chunk_kind == "heading":
            bits: list[str] = []
            if n_retired:
                bits.append(
                    f"retired {n_retired} body chunk"
                    f"{'s' if n_retired != 1 else ''} — their dc<id>s died "
                    "with them, so any [dc<id>] cross-refs into the old "
                    "span now dangle"
                )
            if top:
                bits.append(
                    f"added {len(top)} chunk{'s' if len(top) != 1 else ''}: "
                    + " ".join(str(c.dc) for c in top)
                )
            with _write_advisories() as notices:
                n_kept = len(
                    self.store.drafts.descendant_chunk_ids(block.chunk_id)
                ) - len(inserted)
                if n_kept:
                    bits.append(
                        f"kept {n_kept} child chunk"
                        f"{'s' if n_kept != 1 else ''} (subsections untouched, "
                        "same ids)"
                    )
            if bits:
                body += " — " + "; ".join(bits)
            body += "".join(notices)
        else:
            body = f"edited {block.dc}"
        with _write_advisories() as notices:
            ref = self.store.get_ref(kind="draft", id=int(block.ref_id))
            slug = ref.slug if ref and ref.slug else str(block.ref_id)
            body += _draft_lint.write_abbrev_hints(
                self.store, slug, int(block.ref_id), new_raw, old_text
            )
            body += _draft_lint.citation_form_hint(new_raw)
            body += _draft_lint.whole_paper_cite_hint(self.store, new_raw, old_text)
            body += _draft_lint.pc_cite_claim_hub_hint(self.store, new_raw)
            body += _draft_lint.glyph_cite_hint(self.store, new_raw)
            body += _draft_lint.pin_hint(self.store, new_raw, old_text)
            body += _draft_lint.literal_cite_hint(new_raw)
            body += _draft_lint.bare_identifier_hint(new_raw)
            body += _draft_lint.temperature_form_hint(new_raw)
            body += _draft_lint.math_form_hint(new_raw, old_text)
            body += _draft_lint.house_style_hint(new_raw, "paragraph")
            body += _draft_lint.sentence_start_hint(
                self.store, int(block.ref_id), new_raw, old_text
            )
            body += _draft_lint.bare_xref_hint(new_raw, old_text)
            body += _draft_lint.caption_number_hint(new_raw, block.chunk_kind)
            body += _draft_lint.title_heading_dup_hint(
                self.store,
                int(block.ref_id),
                block.chunk_id,
                block.chunk_kind,
                block.text,
            )
            body += _draft_lint.dangling_edit_hint(self.store, new_raw, old_text)
        body += "".join(notices)
        body += "".join(f"\n\n{notice}" for notice in mention_notices)
        # The chained-edit token: the span sha of what landed, computed
        # inside the write tx, so a follow-up replace-content needs no
        # re-read (``sha:`` for a leaf — same value, one label).
        body += f"\nspan-sha:{span_sha[:12]}"
        return Response(body=body)

    # ── delete: soft-retire ──────────────────────────────────────────

    def delete(
        self,
        *,
        id: str | int | None = None,
        mode: str | None = None,
        confirm: str | None = None,
        reason: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Soft-delete, at whichever granularity ``id`` addresses.

        A **chunk** address (``dc<id>`` / ``¶<base58>``) retires that one
        chunk (``mode='promote'|'cascade'`` for a heading with children).
        A **ref-level** address (the draft's slug, or its numeric ref id)
        retires the whole document — ref ``retired_at`` plus every chunk,
        in one transaction (``store.drafts.retire_draft``), the same
        atomic op behind the reader's type-the-name delete button, and like
        file kinds it needs ``confirm='delete-draft-<slug>'``. The
        owning project todo is left intact: this deletes the document, not
        the project. Both granularities refuse a machine-owned body
        (:meth:`_refuse_if_machine_owned`).

        ``reason=`` is the shared delete audit kwarg: on a ref-level
        delete it lands as a ``deleted`` ``ref_events`` row (the
        ``NumericRefHandler`` tombstone convention, gr503546); on a chunk
        delete it rides ``retire_chunk``'s ``source=`` into the
        ``retired`` ``chunk_events`` row (gr514339 — retirements used to
        carry no audit reason).

        Ref-level delete is what makes the generic per-row delete on
        ``/drive`` work for drafts — that route dispatches this verb with
        the row's slug, and used to bounce off the chunk-only guard.
        """
        raw = str(id).strip() if id is not None else ""
        if not raw:
            raise BadInput(
                'destroy {"path": "draft/delete"} needs a target — a chunk '
                "(id='dc<chunk_id>') or the whole draft (id='<slug>')",
                next='destroy {"path": "draft/delete", "id": "dc42"}',
            )
        r = (reason or "").strip()
        if "~" in raw and _is_draft_chunk_handle(raw.partition("~")[0].strip()):
            raise BadInput(
                f"{raw!r} carries a table row/column selector — delete "
                "targets a chunk (dc<id>) or a whole draft, not a row",
                next='destroy {"path": "draft/delete", "id": "dc42"}  # dropping rows '
                "arrives with drop_rows= in a later slice",
            )
        if not _is_draft_chunk_handle(raw):
            ref = self._resolve_draft_any(raw)  # refuses a machine-owned body
            label = ref.slug or ref.id
            expected = f"delete-draft-{label}"
            if confirm not in (expected, f"delete-draft-{ref.id}"):
                raise BadInput(
                    f"delete on a whole draft ({label}) retires every chunk; "
                    f"pass confirm={expected!r} to proceed, or address one "
                    "chunk with id='dc<chunk_id>'",
                    next=(
                        f"{render_verb('delete', 'draft', id=raw, confirm=expected)}"
                        f" to remove the whole draft, or "
                        'destroy {"path": "draft/delete", "id": "dc42"} for one chunk'
                    ),
                )
            retired = self.store.drafts.retire_draft(ref.id)
            if r:
                self.store.append_event(
                    ref.id, source="agent", event="deleted", payload={"reason": r}
                )
            return Response(
                body=f"deleted draft {label} ({retired} chunks retired) — "
                "recoverable; the owning project todo is untouched"
            )
        handle = raw
        chunk = self.store.drafts.get_draft_chunk(handle)
        if chunk is None:
            raise NotFound(
                f"draft chunk {handle!r} not found",
                next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists live '
                "chunk handles",
            )
        self._refuse_if_machine_owned(int(chunk.ref_id))
        deleted_ids = {chunk.chunk_id}
        if mode == "cascade":
            deleted_ids.update(self.store.drafts.descendant_chunk_ids(chunk.chunk_id))
        self.store.drafts.retire_chunk(
            chunk.dc,
            mode=mode,
            source={"actor": "draft-delete", "reason": r} if r else None,
        )
        self.sync_draft_links(chunk.ref_id, deleted_chunk_ids=deleted_ids)
        return Response(body=f"retired {chunk.dc}")

    # ── structural block edits for the web inline editor ─────────────
    #
    # The reader's Enter / Backspace / ``+`` affordances do multi-step
    # structural edits no single verb expresses (a blank chunk the ``put``
    # verb rejects; an atomic split / merge). They live here — not as
    # ``store.drafts.*`` calls in ``precis_web`` — so the machine-owner
    # refusal, link sync and agent-run attribution stay single-sourced
    # with the verbs (gr343752).

    def insert_blank_block(
        self, ref_id: int, *, chunk_kind: str, after_handle: str
    ) -> Any:
        """Add an empty ``chunk_kind`` chunk right after ``after_handle``
        ("add a blank paragraph, then type into it" — the ``put`` verb's
        empty-``text`` guard would reject this). Returns the new chunk."""
        self._refuse_if_machine_owned(ref_id)
        chunks = self.store.drafts.add_chunks(
            ref_id=ref_id,
            chunk_kind=chunk_kind,
            text="",
            at={"after": after_handle},
        )
        self._attribute_touch([c.chunk_id for c in chunks])
        return chunks[0]

    def split_block(
        self,
        ref_id: int,
        handle: str,
        *,
        before: str,
        after: str,
        tail_kind: str,
        base_sha: str,
    ) -> Any:
        """Split ``handle`` at the caret: it keeps ``before`` (and its
        handle, so cross-refs survive); a new ``tail_kind`` chunk carrying
        ``after`` lands right after it. ``base_sha`` guards the head edit
        (``BadInput`` "changed since you read" on a concurrent write).
        Returns the new tail chunk."""
        self._refuse_if_machine_owned(ref_id)
        head = self.store.drafts.edit_text(handle, before, base_sha=base_sha)
        new = self.store.drafts.add_chunks(
            ref_id=ref_id,
            chunk_kind=tail_kind,
            text=after,
            at={"after": handle},
            split=False,
        )[0]
        self.sync_draft_links(ref_id)
        touched = [new.chunk_id] + ([head.chunk_id] if head is not None else [])
        self._attribute_touch(touched)
        return new

    def merge_prev_block(
        self, ref_id: int, handle: str, prev_handle: str, text: str, *, base_sha: str
    ) -> None:
        """Append ``text`` onto ``prev_handle`` and retire ``handle`` in one
        transaction (``base_sha`` = sha of the previous block's text the
        caller read)."""
        self._refuse_if_machine_owned(ref_id)
        self.store.drafts.merge_prev_block(handle, prev_handle, text, base_sha=base_sha)
        self.sync_draft_links(ref_id)
        prev = self.store.drafts.get_draft_chunk(prev_handle)
        if prev is not None:
            self._attribute_touch([prev.chunk_id])

    # ── helpers ──────────────────────────────────────────────────────

    def _resolve_draft_any(self, id: str | int | None) -> Any:
        """Resolve a draft ref from its slug, its numeric ref id, or a
        ¶handle (a chunk in it), refusing a machine-owned target
        (:meth:`_refuse_if_machine_owned`). Used by every draft-level
        mutating op (``title=``/``authors=``/``not_abbrev=``/
        ``is_abbrev=``/``authoring=``/``scaffold=``, and whole-draft
        :meth:`delete`) — all mutating, so every caller wants the
        guard."""
        s = str(id or "").strip()
        if _is_draft_chunk_handle(s):
            chunk = self.store.drafts.get_draft_chunk(s)
            if chunk is None:
                raise NotFound(
                    f"draft chunk {s} not found",
                    next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists a '
                    "draft's live chunk handles",
                )
            ref = self.store.get_ref(kind="draft", id=int(chunk.ref_id))
            if ref is None:
                raise NotFound(
                    f"draft for chunk {s} not found",
                    next='get {"path": "draft/get"} lists live drafts — the chunk\'s '
                    "owning draft is retired or gone",
                )
        elif s.isdigit():
            # Numeric ref id — the reader addresses drafts this way too
            # (``routes/drafts.py`` ``_draft_ref``), and it's the only
            # handle a slugless draft has.
            ref = self.store.get_ref(kind="draft", id=int(s))
            if ref is None:
                raise NotFound(
                    f"draft ref id {s} not found",
                    next='get {"path": "draft/get"} lists live drafts (slugs and '
                    "numeric ref ids)",
                )
        else:
            ref = resolve_live_slug_ref(self.store, kind="draft", id=s)
        self._refuse_if_machine_owned(ref.id)
        return ref

    def _machine_owner(self, ref_id: int) -> tuple[str, int, str, str | None] | None:
        """``(relation, owner_ref_id, owner_kind, owner_title)`` iff ``ref_id``
        is the SOURCE of an outbound ``dossier-of``/``paper-of`` link (the
        owning process is the link's ``dst``) — else ``None``. One query
        (link + owner ref joined), only ever run from a
        put/edit/delete entry point on a draft that's about to be mutated
        — never from a read path (``get``/``search``)."""
        with self.store.pool.connection() as conn:
            row = conn.execute(
                "SELECT l.relation, l.dst_ref_id, r.kind, r.title "
                "FROM links l JOIN refs r ON r.ref_id = l.dst_ref_id "
                "WHERE l.src_ref_id = %s AND l.relation = ANY(%s) LIMIT 1",
                (ref_id, list(_MACHINE_OWNED_RELATIONS)),
            ).fetchone()
        if row is None:
            return None
        return str(row[0]), int(row[1]), str(row[2]), (str(row[3]) if row[3] else None)

    def _require_known_chunk_kind(self, kind: str) -> None:
        """Refuse a ``chunk_kind=`` that is not a live body kind (gr648737).

        ``chunks.chunk_kind`` has a FK to ``chunk_kinds``; an unknown slug
        (``'paper'``) otherwise surfaces as an opaque ForeignKeyViolation
        / ``[error:Internal]``. Card kinds are paper-card chunks, never
        draft body."""
        with self.store.pool.connection() as conn:
            row = conn.execute(
                "SELECT is_card, deprecated_at IS NOT NULL "
                "FROM chunk_kinds WHERE slug = %s",
                (kind,),
            ).fetchone()
            if row is not None and not row[0] and not row[1]:
                return
            live = [
                str(r[0])
                for r in conn.execute(
                    "SELECT slug FROM chunk_kinds "
                    "WHERE NOT is_card AND deprecated_at IS NULL ORDER BY slug"
                ).fetchall()
            ]
        raise BadInput(
            f"chunk_kind={kind!r} is not a draft chunk kind; one of: "
            + ", ".join(live),
            next='create {"path": "draft/put", "id": "<slug>", "chunk_kind": "paragraph", "text": "…"}'
            " — cite a paper inline with [slug] in the text",
        )

    def _refuse_if_machine_owned(self, ref_id: int) -> None:
        """Raise :class:`Unsupported` when the draft ``ref_id`` is a
        process's machine-managed body (a quest dossier, or its paper
        projection — see the ``_DOSSIER_RELATION``/``_PAPER_RELATION``
        module note).

        Its structure — one code/model-rewritten narrative chunk plus
        ``meta.pinned`` ledger/frontier chunks — is a machine invariant
        enforced by the owning process's own write path
        (:mod:`precis.quest.dossier`, :mod:`precis.quest.tick`), never by
        this handler; markdown-looking prose inside it is intentional
        storage for that process, not authoring debt. This is the exact
        incident this guard exists for: a generic draft-hygiene todo once
        "cleaned up" a dossier through this surface and silently lost its
        entire attempt-tree ledger. Points the caller at the owning ref
        instead of retrying a different write shape.

        The only DB work on the common (unowned) path is
        :meth:`_machine_owner`'s single query — the slug lookup below only
        runs once a violation is already confirmed, on the way to raising.
        """
        owner = self._machine_owner(ref_id)
        if owner is None:
            return
        relation, owner_id, owner_kind, owner_title = owner
        noun = "dossier" if relation == _DOSSIER_RELATION else "reader-facing paper"
        owner_handle = handle_registry.try_format(owner_kind, owner_id) or (
            f"{owner_kind}:{owner_id}"
        )
        label = f" ({owner_title})" if owner_title else ""
        self_ref = self.store.get_ref(kind="draft", id=ref_id, include_deleted=True)
        slug_label = self_ref.slug if self_ref and self_ref.slug else ref_id
        raise Unsupported(
            f"draft {slug_label!r} is the {noun} of {owner_handle}{label} "
            f"(a {relation} machine invariant) — it is written and "
            "structured by that process's own code, not by hand: exactly "
            "one narrative chunk (whole-rewritten every cycle) plus "
            "code/model-managed pinned chunks (a ledger, a frontier tree). "
            "That structure is not a formatting defect to refactor, and "
            "markdown-looking content inside it is intentional storage, "
            "not authoring debt — a generic 'clean this up' pass must "
            "stop here rather than retry a different edit shape. "
            f"put/edit/delete are refused on this draft through this handler.",
            next=(
                f"inspect the owning process instead: {render_verb('get', None, id=owner_handle)}"
            ),
        )

    def _require_chunk_id(self, id: str | int | None, *, verb: str) -> str:
        if id is None or not _is_draft_chunk_handle(str(id)):
            raise BadInput(
                f"{verb} on the draft kind targets a chunk — id='dc<chunk_id>'",
                next=render_verb(verb, "draft", id="dc42"),
                options=self._chunk_id_options(id),
            )
        return str(id)

    def _chunk_id_options(self, id: str | int | None) -> list[str] | None:
        """The chunk-target refusal's ``options=`` (gr523122): when ``id``
        resolves to a draft — its slug, a numeric ref id, or the
        ``<slug>~…`` selector head — the draft's own live ``dc`` handles
        (first 10), so the next call pastes one instead of detouring
        through ``view='toc'``. ``None`` when ``id`` names nothing; the
        read is refusal-path only, matching ``_machine_owner``'s "DB work
        only on the way to raising" rule."""
        head = str(id or "").strip().partition("~")[0].strip()
        if not head:
            return None
        try:
            ref = resolve_live_slug_ref(self.store, kind="draft", id=head)
        except (BadInput, NotFound):
            return None
        dcs = [c.dc for c in self.store.drafts.reading_order(int(ref.id))[:10]]
        return dcs or None

    def sync_draft_links(
        self,
        ref_id: int,
        *,
        restamp_chunk_ids: set[int] | None = None,
        budget: Any = None,
        previous_text: dict[int, str] | None = None,
        notices_out: list[str] | None = None,
        deleted_chunk_ids: set[int] | None = None,
    ) -> int:
        """Materialise graph edges from this draft to every ref its chunks
        reference — the superset grammar (``kind:ref`` mentions, ``¶``
        cross-refs, ``§``/``[pc<id>]`` citations). A reference to a
        **citable source** (paper/patent/finding) becomes a ``cites``
        edge; every other reference (a memory, another draft) is a
        ``related-to`` provenance edge.

        Edges are **chunk-grounded on the source side**: each reference is
        resolved against the individual chunk it sits in, so the edge
        carries that draft chunk as ``src_pos`` (``dc<id>``-granular) — a
        reader can then see *which passage* cites a finding/paper, not just
        that the draft as a whole does, which is what lets the citation
        tree resolve to the originating paragraph. (Resolving over the
        whole concatenated draft, as this once did, threw the source chunk
        away and every edge landed ref-level ``dr<id>``.)

        Replaces the prior ``auto='mention'`` ``cites`` set so a removed
        citation loses its edge — the bibliography mirrors the prose. A
        generated ``related-to`` edge is different (gr826807, Reto's
        ruling): a reference edited out of the prose KEEPS its edge, and
        the sync's notices hint at it with the explicit
        ``link(..., rel='related-to', mode='remove')`` call that drops it —
        removing a link is never a rewording side effect. The hint fires
        only when ``previous_text`` (keyed by source chunk id) named the
        target and the rewrite drops it. Explicit chunk deletion still
        removes generated edges from the chunks it retired. With ``restamp_chunk_ids=None`` it
        re-resolves every chunk; with ``restamp_chunk_ids`` it re-resolves
        only those chunks and carries every other live chunk's existing
        auto-mention edges over unchanged (their text did not change). A
        carried edge keeps its old resolution: one whose target was since
        retired, or a mention that only now resolves, waits for the next
        unscoped sync (chunk delete/move, ``draft_refresh``). Either way an edge whose stored meta already holds what would be
        written is not re-upserted. Best-effort: a resolution failure never
        fails the write — mirrors the note autolinker
        (`_numeric_ref._sync_mention_links`).

        A ``cites`` edge to a ``finding`` hub additionally carries
        ``cited_pub_id`` in ``meta`` — the hub's ``pub_id``
        (:meth:`~precis.store._identifiers_ops.IdentifiersMixin.
        current_pub_ids`) *at the moment the citing prose was written* —
        and ``cited_title``, the hub's title string at that same moment.
        That pair is the version pin ``_draft_lint.find_drifted_cites``
        compares against the hub's live pub_id/title to surface a
        rewording (docs/backlog/cite-pins-hub-version.md); ``cited_title``
        is what lets the drift report quote the old sentence, not just say
        it moved. Because this function can recompute over the whole draft
        (``restamp_chunk_ids=None``), it sees every existing edge, not just
        ones a caller actually just wrote prose for — so
        **advancing the stamp unconditionally is wrong, not just
        imprecise**: the stamp means "this passage's prose was checked
        against this version of the hub", and moving it without the prose
        changing erases the drift signal while the stale paraphrase stays
        on the page. There is no safe direction to over-advance in.
        ``cited_title`` rides the exact same gate as ``cited_pub_id`` —
        it is only ever written in the same branch that writes the pub_id,
        never independently, or the pair could go inconsistent and the
        "was/now" message would lie about what the old sentence said.

        ``restamp_chunk_ids`` is how a caller that DOES know which
        chunk's text it just wrote scopes the stamp: a brand-new edge
        (no ``cited_pub_id`` yet — prose being written right now) is
        always stamped; an existing edge only advances if its source
        chunk is in ``restamp_chunk_ids``. ``None`` (the default, used by
        callers that recompute links as a side effect of something other
        than a known text write) stamps new edges and never advances an
        existing one — the safe direction, since a missed re-stamp only
        leaves a drift signal the author can clear with one edit, while a
        wrong re-stamp silently destroys a real one. Written with
        ``merge_meta=True`` either way, so a meta dict that omits
        ``cited_pub_id`` (an edge that isn't advancing) leaves the
        existing stamp untouched instead of wiping it via the
        ``ON CONFLICT DO UPDATE`` path.

        Job queueing (gr520243): only a *scoped* sync — a caller that
        names the chunk(s) it just wrote — queues datasheet jobs (pull
        for every newly linked part; the BIG-tier facts read for
        explicit ``part:C…`` spellings only, under the per-write and
        daily caps). The unscoped re-resolve (refresh / export /
        taproot / chunk move+delete) links only: it must not mint jobs
        on prose nobody just wrote. Returns how many explicit part
        mentions deferred past the write's facts cap — the caller folds
        it into its reply note. ``budget`` lets one write spanning
        several chunks (the substitute loop) share a single facts
        allowance; ``None`` means a fresh
        :data:`precis.vendor.datasheets.FactsBudget`.
        """
        from precis.utils import draft_markup, mentions

        try:
            chunks = self.store.drafts.reading_order(ref_id)
            ord_by_chunk = self.store.drafts.chunk_ord_map(ref_id)
            # The booted python handler validates qualname mentions against
            # the code index before an anchor mints (gr702978); absent
            # (kind disabled / hub without it) mentions mint nothing.
            _hub = getattr(self, "hub", None)
            py_handler = _hub.handler_for("python") if _hub is not None else None
            # Scoped mode: a caller that names the chunk(s) it just wrote
            # re-resolves only those; every other live chunk keeps the
            # auto-mention edges it already has (carried over below). Its
            # text did not change, so re-resolving it bought nothing and
            # cost a handle lookup per reference — on a ~200-chunk draft
            # that was most of a 30-50 s write (prod, 2026-09-27..10-01).
            scoped_ords: set[int] | None = None
            if restamp_chunk_ids is not None:
                scoped_ords = {
                    o
                    for cid, o in ord_by_chunk.items()
                    if cid in restamp_chunk_ids and o is not None
                }
            # Resolve per chunk so the source draft chunk (its ord) is
            # preserved. (src_ord, dst_ref_id, dst_pos) → desired relation.
            resolved: list[tuple[int | None, Any]] = []
            dst_ids: set[int] = set()
            part_lcscs: set[str] = set()
            explicit_part_lcscs: set[str] = set()
            for c in chunks:
                if (
                    restamp_chunk_ids is not None
                    and c.chunk_id not in restamp_chunk_ids
                ):
                    continue
                # A verbatim ``code`` payload is literal text: handle- and
                # cite-shaped tokens inside it mint no edges (gr592769).
                if c.chunk_kind == "code":
                    continue
                # Mint the lazy part ref for each C-number the re-resolved
                # chunk names so the resolve pass can see it (resolution
                # itself never mints). An uncatalogued C-number mints
                # nothing and stays unlinked (gr520243).
                for lcsc in mentions.extract_part_lcscs(c.text):
                    if lcsc in part_lcscs:
                        continue
                    part_lcscs.add(lcsc)
                    try:
                        self.store.ensure_part_ref(lcsc)
                    except NotFound:
                        continue
                explicit_part_lcscs.update(mentions.extract_explicit_part_lcscs(c.text))
                # Mint the lazy python anchor for each qualname mention the
                # live index resolves, so the resolve pass below sees it
                # (resolution itself never mints). gr702978.
                mentions.mint_python_mentions(self.store, c.text, py_handler)
                targets = draft_markup.resolve_draft_link_targets(
                    self.store, c.text, exclude_ref_id=ref_id
                )
                if not targets:
                    continue
                src_ord = ord_by_chunk.get(c.chunk_id)
                for t in targets:
                    resolved.append((src_ord, t))
                    dst_ids.add(t.dst_ref_id)
            refs_by_id = self.store.fetch_refs_by_ids(list(dst_ids))
            wanted: dict[tuple[int | None, int, int | None], str] = {}
            for src_ord, t in resolved:
                tref = refs_by_id.get(t.dst_ref_id)
                rel = (
                    "cites"
                    if tref is not None and tref.kind in draft_markup.CITABLE_KINDS
                    else "related-to"
                )
                wanted[(src_ord, t.dst_ref_id, t.dst_pos)] = rel
            existing_links = [
                (relation, link)
                for relation in ("cites", "related-to")
                for link in self.store.links_for(
                    ref_id, direction="out", relation=relation
                )
            ]
            if scoped_ords is not None:
                # Scoped mode: carry over the auto-mention edges of every
                # live chunk that was not re-resolved. Liveness is checked
                # on the source chunk id, not its ord (``links_for`` still
                # reports a retired chunk's old ord). A ref-level edge (no
                # source chunk) is never carried: a full recompute never
                # wants one, so below it is dropped when it is a ``cites``
                # edge and kept when ``related-to`` (gr826807).
                for relation, link in existing_links:
                    if (link.meta or {}).get("auto") != "mention":
                        continue
                    if link.src_ord in scoped_ords:
                        continue
                    if link.src_chunk_id not in ord_by_chunk:
                        continue
                    wanted.setdefault(
                        (link.src_ord, link.dst_ref_id, link.dst_ord), relation
                    )
            # Drop stale auto-mention ``cites`` edges (a removed citation,
            # one whose routed relation changed, or one that moved to a
            # different source chunk) — the bibliography mirrors the prose.
            # A generated ``related-to`` edge is KEPT instead (gr826807),
            # ref-level edges included: dropping it is an explicit
            # link(mode='remove'), hinted below.
            # Also record every currently-live edge's meta, keyed the same
            # way as ``wanted`` plus its relation — the stamping loop below
            # needs to tell a brand-new edge from one that already carries
            # a pin.
            existing_meta: dict[
                tuple[int | None, int, int | None, str], dict[str, Any]
            ] = {}
            kept_unmentioned: list[Link] = []
            for relation, link in existing_links:
                existing_meta[
                    (link.src_ord, link.dst_ref_id, link.dst_ord, relation)
                ] = link.meta or {}
                if (link.meta or {}).get("auto") != "mention":
                    continue
                key = (link.src_ord, link.dst_ref_id, link.dst_ord)
                if wanted.get(key) != relation:
                    if relation == "related-to" and not (
                        deleted_chunk_ids
                        and link.src_chunk_id in deleted_chunk_ids
                        and link.src_chunk_id not in ord_by_chunk
                    ):
                        kept_unmentioned.append(link)
                        continue
                    self.store.remove_link(
                        src_ref_id=ref_id,
                        src_pos=link.src_ord,
                        dst_ref_id=link.dst_ref_id,
                        dst_pos=link.dst_ord,
                        relation=relation,
                    )
            if (
                kept_unmentioned
                and previous_text is not None
                and notices_out is not None
            ):
                try:
                    notice = self._kept_mention_notice(
                        ref_id,
                        kept_unmentioned,
                        previous_text,
                        {
                            c.chunk_id: c.text
                            for c in chunks
                            if c.chunk_kind != "code"
                            and (
                                restamp_chunk_ids is None
                                or c.chunk_id in restamp_chunk_ids
                            )
                        },
                        {c.chunk_id: c.text for c in chunks if c.chunk_kind != "code"},
                    )
                except Exception:
                    # The hint is a courtesy; its failure must not cost the
                    # adds and job queueing below.
                    log.warning(
                        "draft: kept-mention hint failed for ref %s",
                        ref_id,
                        exc_info=True,
                    )
                else:
                    if notice:
                        notices_out.append(notice)
            # Version-pin cites to a finding hub (docs/backlog/
            # cite-pins-hub-version.md): batch-fetch the current pub_id
            # for every finding hub this draft cites, so the write loop
            # below stamps ``cited_pub_id`` without a lookup per edge.
            # Non-finding cites (paper/patent) and every ``related-to``
            # edge get no pin — out of scope, meta stays just ``auto``.
            finding_hub_ids = {
                dst
                for (_src_ord, dst, _pos), relation in wanted.items()
                if relation == "cites"
                and (tref := refs_by_id.get(dst)) is not None
                and tref.kind == "finding"
            }
            current_pub_ids = self.store.current_pub_ids(finding_hub_ids)
            # Whole-record cite stamp (gr514384): a ``cites`` edge to a
            # paper typed ``record_type`` carrying zero body chunks gets
            # ``cite_mode='record'`` + ``record_type`` — informational
            # (the fisheye/popover can label the edge); the authoritative
            # predicate stays the live record state, so a stamp gone stale
            # (record gained a body) misleads nothing the live check owns.
            record_dsts = {
                dst
                for (_src_ord, dst, _pos), relation in wanted.items()
                if relation == "cites"
                and (tref := refs_by_id.get(dst)) is not None
                and tref.kind == "paper"
                and record_type_of(getattr(tref, "meta", None))
            }
            live_record_dsts = (
                record_dsts - self.store.refs_with_body_chunks(sorted(record_dsts))
                if record_dsts
                else set()
            )
            # ord → chunk_id (the inverse of ``ord_by_chunk``, built above)
            # to test a resolved edge's source chunk against
            # ``restamp_chunk_ids`` below. ``ord`` is 1:1 with chunk_id for
            # live body chunks, so this is a safe inversion.
            chunk_id_by_ord = {v: k for k, v in ord_by_chunk.items()}
            for (src_ord, dst, pos), relation in wanted.items():
                meta: dict[str, Any] = {"auto": "mention"}
                pub_id = current_pub_ids.get(dst)
                if pub_id is not None:
                    prior = existing_meta.get((src_ord, dst, pos, relation))
                    is_new_edge = prior is None or "cited_pub_id" not in prior
                    src_chunk_id = (
                        chunk_id_by_ord.get(src_ord) if src_ord is not None else None
                    )
                    touched = (
                        restamp_chunk_ids is not None
                        and src_chunk_id in restamp_chunk_ids
                    )
                    # A brand-new edge is prose being written right now —
                    # always stamp it. An edge that already carries a pin
                    # only advances if the write that triggered this sync
                    # is known to have touched its source chunk; otherwise
                    # an unrelated edit elsewhere in the draft would erase
                    # a real drift signal while the stale paraphrase stays
                    # on the page (see the class docstring above).
                    if is_new_edge or touched:
                        meta["cited_pub_id"] = pub_id
                        hub_ref = refs_by_id.get(dst)
                        if hub_ref is not None:
                            meta["cited_title"] = hub_ref.title
                if relation == "cites" and dst in live_record_dsts:
                    meta["cite_mode"] = "record"
                    meta["record_type"] = record_type_of(
                        getattr(refs_by_id[dst], "meta", None)
                    )
                # The upsert keeps ``set_by`` and merges ``meta``, so an edge
                # whose stored meta already holds every key/value we would
                # write is a no-op; skip its round trips (5 per edge).
                prior_meta = existing_meta.get((src_ord, dst, pos, relation))
                if prior_meta is not None and all(
                    prior_meta.get(k) == v for k, v in meta.items()
                ):
                    continue
                self.store.add_link(
                    src_ref_id=ref_id,
                    src_pos=src_ord,
                    dst_ref_id=dst,
                    dst_pos=pos,
                    relation=relation,
                    set_by="agent",
                    meta=meta,
                    merge_meta=True,
                )
            # Only a scoped sync — a text write naming its chunks —
            # queues datasheet jobs. Every linked part pulls; the
            # explicit ``part:C…`` spellings may also queue the BIG-tier
            # facts read, under the per-write + daily spend caps
            # (``queue_mentioned_parts`` owns both). The unscoped
            # re-resolve path links only — a bulk refresh/export/
            # taproot/chunk-move/delete must not mint jobs (gr520243).
            if part_lcscs and restamp_chunk_ids is not None:
                from precis.vendor import datasheets

                hub = self.hub if self.hub is not None else Hub(store=self.store)
                return datasheets.queue_mentioned_parts(
                    self.store,
                    hub.sibling("job"),
                    sorted(part_lcscs),
                    facts_for=explicit_part_lcscs,
                    budget=budget,
                )
            return 0
        except Exception:
            log.warning(
                "draft: autolink mentions failed for ref %s", ref_id, exc_info=True
            )
            return 0

    def _kept_mention_notice(
        self,
        ref_id: int,
        kept: list[Link],
        previous_text: dict[int, str],
        current_text: dict[int, str],
        live_text: dict[int, str],
    ) -> str:
        """The keep-hint for related-to edges whose mention this edit removed.

        Mirrors the memory receipt's hint (gr826807): an edge qualifies
        when the pre-edit chunk named its target and the rewrite drops it.
        A replaced body chunk compares against the new span because the
        replacement may carry forward the mention under a new chunk id.
        Legacy ref-level edges have no source chunk, so they compare the
        edited span's old names against the draft's whole surviving text
        (``live_text``, every live non-code chunk) — while an unedited
        chunk still names the target the mention was not removed, only
        moved out of the edited span (gr830804). The removal call uses
        the edge's source handle, a draft handle for ref-level edges or a
        chunk handle for chunk-grounded edges.
        """
        from precis.handlers._memory_link_receipt import mention_edge_handle
        from precis.utils import draft_markup

        def named(text: str) -> set[tuple[int, int | None]]:
            return {
                (target.dst_ref_id, target.dst_pos)
                for target in draft_markup.resolve_draft_link_targets(
                    self.store, text, exclude_ref_id=ref_id, include_retired=True
                )
            }

        def named_each(texts: Iterable[str]) -> set[tuple[int, int | None]]:
            # Per chunk: a dangling ``[`` in one chunk must not turn a
            # bare handle in the next into a link label.
            found: set[tuple[int, int | None]] = set()
            for text in texts:
                found |= named(text)
            return found

        candidates: dict[int | None, list[Link]] = {}
        for link in kept:
            source_id = link.src_chunk_id
            if source_id is None or source_id in previous_text:
                candidates.setdefault(source_id, []).append(link)
        if not candidates:
            return ""
        replacement_cache: list[set[tuple[int, int | None]]] = []

        def replacement_names() -> set[tuple[int, int | None]]:
            # Deferred: only a chunk-grounded edge whose source chunk was
            # replaced needs the replacement-span fallback.
            if not replacement_cache:
                replacement_cache.append(named_each(current_text.values()))
            return replacement_cache[0]

        dropped: list[tuple[int | None, Link]] = []
        for source_id, links in candidates.items():
            if source_id is None:
                # Old span first, so an unrelated edit costs no draft-wide
                # lookups; then per chunk, since Markdown syntax must not
                # span a chunk boundary.
                wanted = {(link.dst_ref_id, link.dst_ord) for link in links}
                lost = named_each(previous_text.values()) & wanted
                # Rewritten chunks first: a rewording that keeps the target
                # settles the common case without scanning the preceding
                # chunks in reading order.
                rewritten = (live_text[cid] for cid in current_text if cid in live_text)
                others = (t for cid, t in live_text.items() if cid not in current_text)
                for text in itertools.chain(rewritten, others):
                    if not lost:
                        break
                    lost -= named(text)
            else:
                lost = named(previous_text[source_id]) - (
                    named(current_text[source_id])
                    if source_id in current_text
                    else replacement_names()
                )
            dropped.extend(
                (source_id, link)
                for link in links
                if (link.dst_ref_id, link.dst_ord) in lost
            )
        if not dropped:
            return ""
        refs = self.store.fetch_refs_by_ids(
            sorted({link.dst_ref_id for _, link in dropped}),
            include_deleted=True,
        )
        by_src: dict[int | None, list[Link]] = {}
        for source_id, link in dropped:
            by_src.setdefault(source_id, []).append(link)
        sentences: list[str] = []
        for source_id, links in by_src.items():
            src_id = (
                handle_registry.format_handle("draft", ref_id)
                if source_id is None
                else handle_registry.format_handle("draft", source_id, chunk=True)
            )
            handles = [mention_edge_handle(refs, link) for link in links]
            if len(links) == 1:
                subject, mention, pronoun = "this link", "a mention", "it"
            else:
                subject = f"these {len(links)} links"
                mention, pronoun = "mentions", "them"
            sentences.append(
                f"{subject} came from {mention} you just removed: "
                f"{', '.join(handles)}. Keep {pronoun} (default) or drop "
                f"{pronoun}: {render_verb('link', 'draft', id=src_id, target='<handle>', rel='related-to', mode='remove')}"
            )
        return " ".join(sentences)

    def _attribute_touch(self, chunk_ids: list[int]) -> None:
        """Attribute the just-written chunks to the current agent run.

        A no-op unless ``PRECIS_CURRENT_AGENTLOG`` is set (the runner
        threads it onto the ``claude -p`` subprocess); an operator console
        edit or a test that didn't open a log just skips attribution.
        Best-effort — never fails the write."""
        from precis import agentlog

        agentlog.touch_from_env(self.store, chunk_ids=chunk_ids)

    # ── data/table chunks ──────────────────────────────

    def _put_table(
        self,
        slug: str,
        ref: Any,
        *,
        table: str | dict[str, Any] | None,
        caption: str | None,
        regen: dict[str, Any] | None,
        at: dict[str, Any] | None,
        meta: dict[str, Any] | None,
        text: str | None = None,
        columns: list[dict[str, Any]] | None = None,
        rows: list[list[Any]] | None = None,
        footer: dict[str, Any] | None = None,
    ) -> Response:
        """Add a ``chunk_kind='table'`` data chunk: canonical ``meta.table``
        + derived markdown ``text``. ``meta.regen`` (provenance/how-to-rebuild)
        and ``meta.caption`` (legend) are stamped verbatim — both inert, no
        execution.

        ``columns=``/``rows=``/``footer=`` (spreadsheet-tables 2) are the
        split-arg form of ``table={…}`` — a column carries ``formula=``
        (per-row expression over column names, stored id-side) and
        ``footer={'col': 'sum'|…}`` declares aggregates; both are evaluated
        into the stored grid by :func:`evaluate_table` on this write.

        The third input form is a GFM table in ``text=`` (gr592764 — the
        natural first try when an agent already has the grid as markdown):
        an optional ``**…**`` caption line, then the pipe grid. The whole
        ``text=`` must be the table (a stray prose line refuses rather than
        dropping silently), cells get the same Excel-style
        :func:`infer_scalar` typing a ``cell=`` edit applies, and it never
        combines with the data args — one source per write."""
        md, chunk_meta, cap, eval_notes = self._prepare_table_chunk(
            slug,
            table=table,
            caption=caption,
            regen=regen,
            meta=meta,
            text=text,
            columns=columns,
            rows=rows,
            footer=footer,
        )
        chunks = self.store.drafts.add_chunks(
            ref_id=ref.id,
            chunk_kind="table",
            text=md,
            at=at,
            meta=chunk_meta,
            split=False,
        )
        self.sync_draft_links(ref.id)
        self._attribute_touch([c.chunk_id for c in chunks])
        c = chunks[0]
        grid = chunk_meta["table"]
        n_rows, n_cols = len(grid["rows"]), len(grid["header"])
        eval_tail = (
            "; "
            + "; ".join(eval_notes[:8])
            + (f" (+{len(eval_notes) - 8} more)" if len(eval_notes) > 8 else "")
            if eval_notes
            else ""
        )
        budget_warning = _table_budget_warning(c.dc, md, _chunk_display_text(c))
        return Response(
            body=(
                f"added table {c.dc} to {slug} ({n_rows} row"
                f"{'' if n_rows == 1 else 's'} × {n_cols} col"
                f"{'' if n_cols == 1 else 's'}); text is the derived markdown — "
                f"edit table=/caption=/regen=, not text={eval_tail}"
            )
            + budget_warning
            + _draft_lint.caption_number_hint(chunk_kind="table", caption=cap)
            + _draft_lint.pin_hint(self.store, md, table=True)
        )

    @staticmethod
    def _prepare_table_chunk(
        slug: str,
        *,
        table: str | dict[str, Any] | None,
        caption: str | None,
        regen: dict[str, Any] | None,
        meta: dict[str, Any] | None,
        text: str | None,
        columns: list[dict[str, Any]] | None = None,
        rows: list[list[Any]] | None = None,
        footer: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any], str | None, list[str]]:
        tobj: Any = table
        md_caption: str | None = None
        coercions: list[str] = []
        if tobj is None and columns is None and rows is None and footer is None:
            if text is not None and str(text).strip():
                parsed = strict_markdown_table(str(text))
                if parsed is None:
                    raise BadInput(
                        "a table chunk's text= must be ONLY a markdown "
                        "table — an optional **caption** line, then the "
                        "pipe grid (header, |---| separator, rows)",
                        # + concat, not an f-string: a '|' grid inside a
                        # JoinedStr trips the render-DRY guard.
                        next=render_verb(
                            "put",
                            "draft",
                            id=slug,
                            chunk_kind="table",
                            text="| x | y |\n|---|---|\n| 1 | 2 |",
                        ),
                    )
                tobj = {
                    "header": parsed["header"],
                    "rows": [[infer_scalar(c) for c in r] for r in parsed["rows"]],
                }
                from precis.utils.table_data import cell_text

                header = parsed["header"]
                for ri, literals in enumerate(parsed["rows"]):
                    for ci, literal in enumerate(literals):
                        stored = tobj["rows"][ri][ci]
                        if cell_text(stored) != literal:
                            col = header[ci] if ci < len(header) else f"col {ci + 1}"
                            coercions.append(
                                f"row {ri + 1} {col}: {literal!r} stored as {stored!r}"
                            )
                md_caption = parsed.get("caption")
            else:
                raise BadInput(
                    "a table chunk requires table={header, rows}, "
                    "columns=+rows=, or a markdown table in text=",
                    next=(
                        f"{render_verb('put', 'draft', id=slug, chunk_kind='table', table={'header': ['x', 'y'], 'rows': [[1, 2], [3, 4]]}, caption='…', at={'last': True})}"
                    ),
                )
        elif text is not None and str(text).strip():
            raise BadInput(
                "a table chunk takes its data from ONE source — text= does "
                "not combine with table=/columns=/rows=/footer=",
                next="the legend is caption=; pass the grid as table= "
                "(or columns=+rows=), or alone as a markdown table in text=",
            )
        if isinstance(tobj, str):
            try:
                tobj = json.loads(tobj)
            except json.JSONDecodeError:
                pass  # normalise raises the honest error
        if tobj is None:
            tobj = {}
        if isinstance(tobj, dict):
            # Split args compose with a table= dict — a given arg
            # overrides the same-named dict key.
            if columns is not None:
                tobj = {**tobj, "columns": columns}
            if rows is not None:
                tobj = {**tobj, "rows": rows}
            if footer is not None:
                tobj = {**tobj, "footer": footer}
        input_notes: list[str] = []
        norm = normalize_table(tobj, notes=input_notes)
        norm, eval_notes = evaluate_table(
            norm,
            # Every formula here is caller-supplied THIS write — a name
            # that resolves to no column refuses (a typo must not land).
            declared={c["id"] for c in norm.get("columns") or [] if c.get("formula")},
        )
        if coercions:
            input_notes.append(
                "coercions: "
                + "; ".join(coercions[:5])
                + (f" (+{len(coercions) - 5} more)" if len(coercions) > 5 else "")
                + "; send table= rows as JSON strings to keep literals"
            )
        eval_notes = input_notes + eval_notes
        # caption= wins over the markdown ``**…**`` caption line; an
        # explicit empty caption= clears it.
        cap = md_caption if caption is None else (caption.strip() or None)
        md = table_to_markdown(norm, caption=cap)
        chunk_meta = dict(meta or {})
        chunk_meta["table"] = norm
        if cap is not None:
            chunk_meta["caption"] = cap
        if regen is not None:
            chunk_meta["regen"] = regen
        return md, chunk_meta, cap, eval_notes

    def _edit_table(
        self,
        handle: str,
        chunk: Any,
        *,
        table: str | dict[str, Any] | None,
        caption: str | None,
        regen: dict[str, Any] | None,
        cell: str | dict[str, Any] | None = None,
        find: str | None = None,
        text: str | None = None,
        sub: dict[str, Any] | str | None = None,
        footer: dict[str, Any] | None = None,
        base_sha: str | None,
        dry_mode: str | None = None,
        mode: str | None = None,
        patch: str | None = None,
        toon: str | None = None,
        base: str | None = None,
        add_column: dict[str, Any] | None = None,
        drop_column: str | None = None,
        rename_column: Any = None,
        move_column: str | None = None,
        move_row: str | None = None,
        rows: list[Any] | None = None,
        at: Any = None,
        drop_rows: list[Any] | None = None,
        sort: str | None = None,
    ) -> Response:
        """Edit a chunk_kind='table' chunk — precedence (the shipped draft-table-editing proposal item 1, git history): (1) ``table=`` replaces the whole
        canonical structure; (2) ``cell='<row-id>.<col-id>'`` + ``text=``
        — or the one-arg dict ``cell={'row','col','value'}`` (stable ids —
        spreadsheet-tables 1a, no A1; the dict spelling is gr592840) —
        sets ONE field via :func:`set_cell`; (3)
        ``find=`` (literal, paired with ``text=`` as the replacement) or
        ``sub=`` (regex, ``{find,replace,flags}``/``s/…/…/``) find-replaces
        across every string cell via :func:`find_replace_cells`, refusing (chunk
        untouched) on zero matches — mirrors the prose find-replace guard;
        (4) ``caption=``/``regen=`` alone patch metadata only; (5) otherwise a
        table's ``text=`` is derived, never hand-edited — reject.
        Whichever path fires, the markdown is re-derived from the SAME
        resolved data + caption and persisted through one ``edit_text`` call.

        A chunk with no canonical ``meta.table`` — a LaTeX import flagged
        ``needs-table-review`` — is recovered from its own raw text via
        :func:`table_payload`, the same function the read path uses, and the
        stale flag is cleared once a grid is persisted (gripe 263197). Only a
        chunk that recovery genuinely cannot parse still refuses. A
        ``\\label{...}`` recovered along with the grid is persisted into
        ``meta.label`` on every write that touches this chunk (both the
        raw-LaTeX in-place patch below and this markdown re-derivation), so
        the cross-reference anchor survives even once the source stops
        being raw LaTeX (gripe 271129); a residual parse-miss corner (a
        label the raw text visibly has but couldn't be confidently
        extracted) surfaces as a warning hint on the response instead of
        silently vanishing.

        ``dry_mode`` (``'diff'``/``'full'``, from ``normalize_dry_run`` —
        None means "apply for real") renders the same preview as the plain
        text-edit paths and writes nothing: no ``edit_text``, no
        ``meta.table``/caption/flag patch, no ``chunk_events`` row
        (gr273955 residual — a table chunk used to reject dry_run
        unconditionally). The ops with their own op reply (patch=, toon=,
        the structure ops, footer=) preview through that reply instead —
        the changed surface as TOON — since their change may not show in
        a text diff at all (gr685369: the footer line is not part of the
        derived markdown)."""
        if chunk is None or chunk.chunk_kind != "table":
            raise BadInput(
                "table=/cell=/find=/sub=/caption=/regen=/footer= apply only "
                "to a chunk_kind='table' chunk",
                next='create {"path": "draft/edit", "id": "dc<chunk_id>", "table": {}}',
            )
        # Exactly one *mutation selector* per edit — table=/cell=/find=/sub=
        # each pick a different data-mutation path (full replace / one field
        # / cell find-replace), and silently favoring one over the others
        # (the old table > cell > find/sub fallthrough) is a footgun: a
        # caller who passes two believes both applied. caption=/regen= are
        # NOT selectors — they're metadata that may legitimately ride along
        # with table= (set data + legend together); text= is the operand for
        # cell=/find=, not a selector itself. footer= (spreadsheet-tables 2,
        # aggregate spec {col: func}) IS a selector — it rewrites the
        # table's schema + recomputed footer_values on its own.
        _selectors = [
            name
            for name, val in (
                ("table", table),
                ("cell", cell),
                ("find", find),
                ("sub", sub),
                ("footer", footer),
                ("patch", patch),
                ("toon", toon),
                ("add_column", add_column),
                ("drop_column", drop_column),
                ("rename_column", rename_column),
                ("move_column", move_column),
                ("move_row", move_row),
                ("rows", rows),
                ("drop_rows", drop_rows),
                ("sort", sort),
            )
            if val is not None
        ]
        if len(_selectors) > 1:
            raise BadInput(
                f"conflicting table edit selectors: {', '.join(s + '=' for s in _selectors)} "
                "— pass only one of table=/cell=/find=/sub=/footer=/patch=/toon= "
                "or a structure op per edit",
                next=f"{render_verb('edit', 'draft', id=chunk.dc, **{_selectors[0]: f'<{_selectors[0]}>'})}  "
                "# one selector at a time",
            )
        if at is not None and not (
            rows is not None
            or add_column is not None
            or move_column is not None
            or move_row is not None
        ):
            raise BadInput(
                "at= positions a row/column insert or move — it needs "
                "rows=, add_column=, move_column= or move_row=",
                next='create {"path": "draft/edit", "id": "dc<id>", "rows": [[]], "at": {"after": "<row id>"}}',
            )
        cur = self.store.drafts.draft_chunk_meta(handle)
        cur_table = cur.get("table")
        # Compare-and-swap baseline for every write below: the write's
        # ``edit_text`` locks the row FOR UPDATE and refuses unless the
        # stored ``meta.table`` still equals this snapshot — a concurrent
        # write landing between this read and the write can no longer be
        # silently clobbered (the ``base=`` journal check ran on this
        # same snapshot). Updated when a write below changes the stored
        # baseline mid-flow (the minted-legacy persist).
        cas_table = cur_table
        # Lazy mint (spreadsheet-tables 1a, spec §13): a pre-schema
        # canonical table — ``meta.table = {header, rows}`` only, from
        # before the column schema — gains stable ids on its first write
        # touch. Normalise on read so EVERY selector path below persists
        # them: cell=/find=/sub= through the write at the tail,
        # caption=/regen= via ``norm = cur_table``. ``resolve_cell``
        # works against the minted table in-memory; the cell= branch
        # additionally persists the mint before a refusing raise so the
        # refusal's options=/get hints are true afterwards (a malformed
        # legacy table that normalise can't fix refuses honestly here
        # instead). Skipped when ``table=`` is given — a whole-grid
        # replace never reads the old grid's shape, so a malformed
        # legacy ``meta.table`` must not block the one edit that
        # repairs it.
        minted_legacy = False
        if (
            table is None
            and toon is None
            and isinstance(cur_table, dict)
            and not _table_has_stable_ids(cur_table)
        ):
            cur_table = normalize_table(cur_table)
            minted_legacy = True
        # Read/write divergence repair (gripe 263197). A LaTeX-imported chunk
        # flagged `needs-table-review` carries its grid only as raw LaTeX in
        # `text`, with no canonical `meta.table` — so every structured door
        # below refused it, while `get()` rendered it perfectly, because the
        # READ path (`table_payload`) recovers the grid from that same raw
        # text. Recover here through the SAME function so both paths agree.
        #
        # This is a deterministic re-parse of the chunk's own stored text, NOT
        # a hand-reconstructed grid — the distinction that matters, since
        # hand-typing `table={header, rows}` risks mangling live append-only
        # content. The flags are largely stale: they were written by an older
        # parser, and today's `parse_latex_table` recovers 244 of dr42995's
        # 251 flagged chunks (97%). The other 7 still hit `no_data_err`, so
        # the honest refusal survives where recovery genuinely fails.
        recovered_caption: str | None = None
        # The chunk's `\label{...}` (gripe 271129), recovered
        # alongside the grid so a persisted write can carry it forward in
        # `meta.label` instead of dropping it — see the two `patch["label"]`
        # / `meta_patch` sites below.
        recovered_label: str | None = None
        # True iff `cur_table` above was recovered from raw LaTeX (not from
        # canonical `meta.table`, nor from the derived-markdown fallback) —
        # the source :func:`table_payload` reaches only via
        # :func:`parse_latex_table`. Drives the in-place LaTeX patch below
        # (gripe 271129): for THIS source, the parsed grid stays the
        # addressing model but never becomes the serialisation.
        is_latex_source = False
        if not cur_table:
            recovered = table_payload(cur, chunk.text)
            if recovered and recovered.get("header"):
                try:
                    cur_table = normalize_table(
                        {
                            "header": recovered["header"],
                            "rows": recovered.get("rows") or [],
                        }
                    )
                    recovered_caption = recovered.get("caption") or None
                    recovered_label = recovered.get("label") or None
                    is_latex_source = parse_markdown_table(chunk.text or "") is None
                except Exception:
                    cur_table = None  # ragged parse — fall through to refusal
        # Guard (gripe 271129 item 3): a raw LaTeX source that visibly has a
        # `\label{...}` but that :func:`parse_latex_table` couldn't
        # confidently extract (malformed braces, e.g.) would otherwise lose
        # it in total silence — surface a warning hint instead. Once
        # `recovered_label` IS captured, both persist paths below carry it
        # into `meta.label`, so this only fires on the residual parse-miss
        # corner.
        label_loss_hint = ""
        #: Note on the reply when a cell= write landed while other
        #: pre-gate stored cells still carry control characters —
        #: lists each remaining offender with its cell= repair call.
        ctrl_note = ""
        if (
            is_latex_source
            and not recovered_label
            and re.search(r"\\label\s*\{", chunk.text or "")
        ):
            label_loss_hint = (
                " (warning: this chunk's raw text has a \\label{…} that "
                "could not be confidently parsed — check it manually before "
                "trusting any \\ref pointing here)"
            )
        no_data_err = BadInput(
            "this table chunk has no stored data — pass table={header, rows}",
            next='create {"path": "draft/edit", "id": "dc<chunk_id>", "table": {"header": [], "rows": []}}',
        )
        _structure_op = next(
            (
                n
                for n, v in (
                    ("patch", patch),
                    ("add_column", add_column),
                    ("drop_column", drop_column),
                    ("rename_column", rename_column),
                    ("move_column", move_column),
                    ("move_row", move_row),
                    ("rows", rows),
                    ("drop_rows", drop_rows),
                    ("sort", sort),
                )
                if v is not None
            ),
            None,
        )
        if (
            is_latex_source
            and cur_table
            and (
                cell is not None
                or find is not None
                or sub is not None
                or _structure_op is not None
            )
        ):
            if cell is not None:
                # Spreadsheet-tables 1a: cells are addressed by stable ids
                # (``cell='<row-id>.<col-id>'``), which a LaTeX-sourced
                # chunk does not have — the first cell edit CONVERTS the
                # chunk to the canonical id-addressed grid (Reto
                # 2026-10-26: raw LaTeX layout is lost; the recovered
                # label/caption persist in meta). The just-minted ids can't
                # match the caller's address, so the edit itself is refused
                # naming them — the retry with real ids lands.
                if caption is not None or regen is not None:
                    raise BadInput(
                        "caption=/regen= don't apply together with a cell= "
                        "edit on this LaTeX-sourced table chunk",
                        next=f"{render_verb('edit', 'draft', id=chunk.dc, cell='<cell>', text='…')}"
                        "  # then caption=/regen= separately",
                    )
                # Cheap gates BEFORE the lossy conversion: an A1
                # ('B2') or otherwise malformed address can never match
                # the ids about to be minted — and a missing, doubled
                # or non-scalar new value is invalid on ANY table.
                # Refuse while nothing is written, rather than
                # converting first and refusing after (conversion is
                # reserved for a well-formed call that names no minted
                # id). The dict spelling (gr592840) is well-formed
                # here; its 'value' key supplies the new content the
                # same way text= does.
                split_cell_address(cell)
                _cell_write_value(cell, text, chunk.dc)
                norm_conv = cur_table
                cap_c = cur.get("caption") or recovered_caption or None
                md_conv = table_to_markdown(norm_conv, caption=cap_c)
                conv_patch: dict[str, Any] = {"table": norm_conv}
                if recovered_label:
                    conv_patch["label"] = recovered_label
                if cur.get("flag") == "needs-table-review":
                    conv_patch["flag"] = None
                if dry_mode is not None:
                    return self._render_draft_dry_run(
                        chunk.dc,
                        chunk.text or "",
                        md_conv,
                        mode=dry_mode,
                        note=(
                            "would convert this LaTeX-sourced table to the "
                            "canonical id-addressed grid (raw LaTeX layout "
                            "is dropped)"
                        ),
                    )
                c = self.store.drafts.edit_text(
                    handle,
                    md_conv,
                    base_sha=base_sha,
                    meta_patch=conv_patch,
                    expect_table=cas_table,
                )
                if c is not None:
                    self._attribute_touch([c.chunk_id])
                    self.sync_draft_links(c.ref_id, restamp_chunk_ids={c.chunk_id})
                # The ids were minted inside this call, so the caller's
                # address can never name one — refuse naming the real ids
                # (the retry lands on the now-canonical chunk).
                row_ids = [rm.get("id") for rm in norm_conv.get("rowmeta", [])]
                col_ids = [cc.get("id") for cc in norm_conv.get("columns", [])]
                raise BadInput(
                    f"cell={cell!r} named no id — but the edit DID "
                    f"convert {(c or chunk).dc} to the canonical grid: "
                    f"rows={row_ids[:12]}, cols={col_ids}. Raw LaTeX "
                    "layout was dropped (caption/label kept in meta).",
                    next=f"retry with a real address: "
                    f"{render_verb('edit', 'draft', id=chunk.dc, cell=f'{row_ids[0]}.{col_ids[0]}', text='…')}"
                    if row_ids and col_ids
                    else f"{render_verb('get', 'draft', id=chunk.dc)}",
                )
            if _structure_op is not None:
                # Spreadsheet-tables 1b: patch= and the structure ops need
                # the stable ids a LaTeX-sourced chunk doesn't have — the
                # first such edit CONVERTS it to the canonical id-addressed
                # grid (same conversion as cell= above: raw LaTeX layout
                # dropped, caption/label kept in meta) and then refuses
                # naming the just-minted ids; the retry lands.
                if caption is not None or regen is not None:
                    raise BadInput(
                        f"caption=/regen= don't apply together with a "
                        f"{_structure_op}= edit on this LaTeX-sourced table "
                        "chunk",
                        next=f"{render_verb('edit', 'draft', id=chunk.dc, **{_structure_op: f'<{_structure_op}>'})}  "
                        "# then caption=/regen= separately",
                    )
                norm_conv = cur_table
                cap_c = cur.get("caption") or recovered_caption or None
                md_conv = table_to_markdown(norm_conv, caption=cap_c)
                conv_mpatch: dict[str, Any] = {"table": norm_conv}
                if recovered_label:
                    conv_mpatch["label"] = recovered_label
                if cur.get("flag") == "needs-table-review":
                    conv_mpatch["flag"] = None
                if dry_mode is not None:
                    return self._render_draft_dry_run(
                        chunk.dc,
                        chunk.text or "",
                        md_conv,
                        mode=dry_mode,
                        note=(
                            "would convert this LaTeX-sourced table to the "
                            "canonical id-addressed grid (raw LaTeX layout "
                            "is dropped)"
                        ),
                    )
                c = self.store.drafts.edit_text(
                    handle,
                    md_conv,
                    base_sha=base_sha,
                    meta_patch=conv_mpatch,
                    expect_table=cas_table,
                )
                if c is not None:
                    self._attribute_touch([c.chunk_id])
                    self.sync_draft_links(c.ref_id, restamp_chunk_ids={c.chunk_id})
                row_ids = [rm.get("id") for rm in norm_conv.get("rowmeta", [])]
                col_ids = [cc.get("id") for cc in norm_conv.get("columns", [])]
                raise BadInput(
                    f"{_structure_op}= needs the table's stable ids — but "
                    f"the edit DID convert {(c or chunk).dc} to the "
                    f"canonical grid: rows={row_ids[:12]}, cols={col_ids}. "
                    "Raw LaTeX layout was dropped (caption/label kept in "
                    "meta).",
                    next=f"{render_verb('get', 'draft', id=chunk.dc, view='toon')} "
                    "for the id-addressed grid, then retry",
                )
            # Non-destructive path for a LaTeX-sourced chunk (gripe 271129):
            # patch the raw LaTeX text in place instead of re-deriving
            # markdown from the (lossy) parsed grid below — that
            # re-derivation drops `\label{}` (dangling `\ref`s elsewhere),
            # flattens `\multicolumn` spans onto the wrong column, and
            # loses booktabs rules / `\,` thin spaces. `cur_table` above
            # still supplies the row/col ADDRESSING for `cell=`; it never
            # becomes the serialisation.
            return self._edit_latex_table_in_place(
                handle,
                chunk,
                cur_table=cur_table,
                find=find,
                sub=sub,
                text=text,
                caption=caption,
                regen=regen,
                base_sha=base_sha,
                dry_mode=dry_mode,
                recovered_label=recovered_label,
                label_loss_hint=label_loss_hint,
            )
        # Persist the lazy mint BEFORE an id-addressed op runs on a
        # pre-schema table (spreadsheet-tables 1b): the op's refusals
        # (unmatched patch row, unknown drop_rows id, …) must name ids a
        # follow-up ``get`` actually shows — the same write-then-refuse
        # contract as ``cell=`` above.
        if minted_legacy and _structure_op is not None and dry_mode is None:
            assert isinstance(cur_table, dict)  # minted_legacy implies normalized
            self._persist_minted_table_ids(handle, cur, cur_table)
            minted_legacy = False
            cas_table = cur_table  # the stored baseline is now the minted table
        if mode in ("update", "upsert") and patch is None:
            raise BadInput(
                f"mode={mode!r} applies to patch= — it has no meaning "
                "for the other table ops",
                next='create {"path": "draft/edit", "id": "dc<id>", "patch": "<toon>", "mode": "upsert"}',
            )
        replace_count: int | None = None
        patch_report: dict[str, Any] | None = None
        op_reply: str | None = None
        reply_rows: list[str] | None = None
        reply_cols: list[str] | None = None
        # Column ids whose formula the caller supplied THIS write —
        # compiled strict by evaluate_table (a new/changed formula
        # naming no column refuses; only a stored formula may decay to
        # #REF when its column is dropped by a later edit).
        input_notes: list[str] = []
        declared: set[str] = set()
        if table is not None:
            tobj: Any = table
            if isinstance(tobj, str):
                try:
                    tobj = json.loads(tobj)
                except json.JSONDecodeError:
                    tobj = table  # normalise raises the honest error
            if isinstance(cur_table, dict) and isinstance(tobj, dict):
                # A whole-grid replace re-mints every id the caller did
                # NOT re-supply. Feed the replaced table's dead ids —
                # its whole retired pool, plus the live ids missing from
                # the new grid — into the normalise as ``retired_ids``
                # so a fresh mint can never collide with (resurface)
                # one, and a stored ``[dc<N>~<id>]`` mention reports
                # dangling instead of silently pointing at a re-minted
                # row (spreadsheet-tables 1a: a deleted id never
                # reappears). Ids the caller supplies in
                # columns/rowmeta stay live (an edit rewrites cells,
                # not identities — ``table={**meta.table, rows: …}``
                # round-trips); the retired pool itself is NOT
                # subtracted, so a deleted id still refuses
                # ("already taken") if a caller tries to resurrect it.
                dead = {str(i) for i in cur_table.get("retired_ids") or []}
                supplied = {
                    str(e["id"])
                    for e in (
                        *(tobj.get("columns") or []),
                        *(tobj.get("rowmeta") or []),
                    )
                    if isinstance(e, dict) and e.get("id")
                }
                dead.update(
                    str(e["id"])
                    for e in (
                        *(cur_table.get("columns") or []),
                        *(cur_table.get("rowmeta") or []),
                    )
                    if isinstance(e, dict)
                    and e.get("id")
                    and str(e["id"]) not in supplied
                )
                tobj = {
                    **tobj,
                    "retired_ids": sorted(
                        dead | {str(i) for i in (tobj.get("retired_ids") or [])}
                    ),
                }
            norm = normalize_table(tobj, notes=input_notes)
            declared.update(
                c["id"] for c in norm.get("columns") or [] if c.get("formula")
            )
        elif cell is not None:
            # One cell write, two spellings (gr592840): the new value
            # rides in ``text=`` — ``cell='<row-id>.<col-id>'`` or a
            # bare ``{'row','col'}`` dict — or inside the one-arg dict
            # ``{'row','col','value'}``. Both given refuse (the write
            # would be ambiguous); neither given refuses.
            if isinstance(cell, dict):
                # Shape gate first — a typo'd key (``'valu'``) names
                # itself rather than reading back as "needs value".
                split_cell_address(cell)
            new_value = _cell_write_value(cell, text, chunk.dc)
            if not cur_table:
                raise no_data_err
            try:
                # ``cell`` is str|dict — split_cell_address inside
                # resolve_cell refuses the legacy positional-int dict
                # with the id-form next=.
                norm = set_cell(cur_table, cell, new_value)
            except BadInput as exc:
                # On a pre-schema table the ids exist only in memory so
                # far — persist the mint before the refusal lands, else
                # the refusal's options= (and a follow-up get) would name
                # ids that were never stored. Same write-then-refuse
                # contract as the LaTeX-source conversion above; the
                # re-raise names it so the write isn't silent.
                if minted_legacy and dry_mode is None:
                    self._persist_minted_table_ids(handle, cur, cur_table)
                    raise BadInput(
                        f"{exc.cause} — this pre-schema table had no ids; "
                        "they were just minted and stored (get shows "
                        "them)",
                        next=exc.next,
                        options=exc.options,
                    ) from None
                if isinstance(new_value, str) and TABLE_CTRL_RE.search(new_value):
                    # The incoming value itself carries a control
                    # character — the gate still applies to the
                    # caller's own write (no surgical landing).
                    raise _stored_ctrl_hint(exc, cur_table, chunk.dc) from exc
                hint = _stored_ctrl_hint(exc, cur_table, chunk.dc, skip=cell)
                if hint is exc:
                    raise hint from exc
                # The refusal fired only on OTHER pre-gate stored
                # cells — none of them is in the caller's input, so
                # refusing here would loop forever (every write
                # re-normalises the whole grid; with >=2 offenders no
                # single-cell repair can ever be last). The stored-ctrl
                # gate ignores stored characters outside the addressed
                # cell on this path: the write lands surgically (the
                # grid can't be re-normalised while offenders remain)
                # and the reply notes what is left, one cell= repair
                # call each.
                rows2 = [list(r) for r in cur_table["rows"]]
                ri, ci = resolve_cell(cur_table, cell)
                rows2[ri][ci] = cell_scalar(new_value)
                norm = {**cur_table, "rows": rows2}
                ctrl_note = f"; note: {hint}"
            ri, _ci = resolve_cell(cur_table, cell)
            reply_rows = [norm["rowmeta"][ri]["id"]]
            op_reply = f"edited table {chunk.dc}{ctrl_note}"
        elif find is not None or sub is not None:
            if not cur_table:
                raise no_data_err
            if find is not None:
                if not find:
                    raise BadInput(
                        "find= must be a non-empty string (the exact cell "
                        "text to locate)",
                        next=f"{render_verb('edit', 'draft', id=chunk.dc, find='old', text='new')}",
                    )
                if text is None:
                    raise BadInput(
                        "find-replace requires text= (the replacement "
                        "value; pass '' to blank the matched cell content)",
                        next=f"{render_verb('edit', 'draft', id=chunk.dc, find=find, text='')}",
                    )
                pattern, replacement, is_regex = find, str(text), False
            else:
                assert sub is not None
                f, r, flags = self._parse_sub_expr(sub)
                # find_replace_cells takes a bare pattern (no separate flags
                # arg) — fold the vi-style case-fold/dot-all letters in as an
                # inline group; 'm' (multiline) is a no-op on a single cell.
                prefix = "".join(f"(?{c})" for c in flags if c in "is")
                pattern, replacement, is_regex = prefix + f, r, True
            try:
                norm, replace_count = find_replace_cells(
                    cur_table, pattern, replacement, regex=is_regex
                )
            except BadInput as exc:
                raise _stored_ctrl_hint(exc, cur_table, chunk.dc) from exc
            if replace_count == 0:
                mint_note = " — the table was left unchanged."
                if minted_legacy and dry_mode is None:
                    self._persist_minted_table_ids(handle, cur, cur_table)
                    mint_note = (
                        " — no cell was replaced, but this pre-schema "
                        "table's row/col ids were just minted and stored "
                        "(get shows them)."
                    )
                raise BadInput(
                    f"no cell matches /{pattern}/ in {chunk.dc}{mint_note}",
                    next=f"{render_verb('get', 'draft', id=chunk.dc)}",
                )
        elif patch is not None:
            # spreadsheet-tables 1b §9: TOON subset patch — columns by id
            # or name, rows by id or declared key column; '' = unchanged,
            # 'null' = clear; mode='update' (default) refuses the whole
            # patch on any unmatched row, 'upsert' appends them.
            if not cur_table or not cur_table.get("columns"):
                raise no_data_err
            try:
                norm, patch_report = apply_patch(
                    cur_table,
                    str(patch),
                    mode="upsert" if mode == "upsert" else "update",
                )
            except BadInput as exc:
                raise _stored_ctrl_hint(exc, cur_table, chunk.dc) from exc
            op_reply = (
                f"patched table {chunk.dc}: {patch_report['changed_cells']} "
                f"cell(s) in {len(patch_report['changed_row_ids'])} row(s)"
                + (
                    f"; appended {len(patch_report['appended_row_ids'])} row(s)"
                    if patch_report["appended_row_ids"]
                    else ""
                )
            )
            reply_rows = (
                patch_report["changed_row_ids"] + patch_report["appended_row_ids"]
            )
        elif toon is not None:
            # §9: full replace — calculated/pulled columns may be omitted
            # (they persist); '#' cells carry the row ids to keep.
            try:
                norm = table_from_toon(
                    cur_table if isinstance(cur_table, dict) else {}, str(toon)
                )
            except BadInput as exc:
                raise _stored_ctrl_hint(exc, cur_table, chunk.dc) from exc
            op_reply = f"replaced table {chunk.dc}"
            # Compare live identities, not retired-id history: omitted derived
            # columns survive table_from_toon and must count as kept.
            for label, key in (("rows", "rowmeta"), ("columns", "columns")):
                before_ids = [item["id"] for item in (cur_table or {}).get(key, [])]
                new_ids = {item["id"] for item in norm[key]}
                retired = [item for item in before_ids if item not in new_ids]
                kept = len(set(before_ids) & new_ids)
                op_reply += (
                    f"; {label}: {kept} kept, {len(new_ids) - kept} added, "
                    f"{len(retired)} retired"
                )
                if retired:
                    listed = ", ".join(retired[:20])
                    if len(retired) > 20:
                        listed += f", … (+{len(retired) - 20} more)"
                    op_reply += f" ({listed})"
            if " retired (" in op_reply:
                op_reply += (
                    "; use patch= for subset edits to preserve omitted rows and columns"
                )
        elif add_column is not None:
            if not cur_table:
                raise no_data_err
            old_ids = {c.get("id") for c in cur_table.get("columns") or []}
            try:
                norm = op_add_column(cur_table, add_column, at)
            except BadInput as exc:
                raise _stored_ctrl_hint(exc, cur_table, chunk.dc) from exc
            newc = next(c for c in norm["columns"] if c["id"] not in old_ids)
            op_reply = f"added column {newc['name']} ({newc['id']})"
            reply_cols = [newc["id"]]
            if newc.get("formula"):
                declared.add(newc["id"])
        elif drop_column is not None:
            if not cur_table:
                raise no_data_err
            dropped_col = next(
                (
                    c
                    for c in cur_table.get("columns") or []
                    if c.get("id") == drop_column or c.get("name") == drop_column
                ),
                None,
            )
            try:
                norm = op_drop_column(cur_table, drop_column)
            except BadInput as exc:
                raise _stored_ctrl_hint(exc, cur_table, chunk.dc) from exc
            op_reply = f"dropped column {drop_column}"
            dropped_footer = (cur_table.get("footer") or {}).get(
                (dropped_col or {}).get("id")
            )
            if dropped_footer:
                # The column's footer aggregate went with it — say so
                # rather than silently losing the spec.
                op_reply += f"; its footer {dropped_footer}() went with it"
        elif rename_column is not None:
            if not cur_table:
                raise no_data_err
            try:
                norm = op_rename_column(cur_table, rename_column)
            except BadInput as exc:
                raise _stored_ctrl_hint(exc, cur_table, chunk.dc) from exc
            renamed = next(
                (
                    c
                    for c, o in zip(
                        norm["columns"],
                        cur_table.get("columns") or [],
                        strict=False,
                    )
                    if c.get("id") == o.get("id") and c.get("name") != o.get("name")
                ),
                None,
            )
            if renamed is not None:
                op_reply = f"renamed column {renamed['id']} → {renamed['name']}"
                reply_cols = [renamed["id"]]
            else:
                op_reply = f"renamed column {rename_column}"
        elif move_column is not None:
            if not cur_table:
                raise no_data_err
            try:
                norm = op_move_column(cur_table, move_column, at)
            except BadInput as exc:
                raise _stored_ctrl_hint(exc, cur_table, chunk.dc) from exc
            op_reply = f"moved column {move_column}"
            cid = next(
                c["id"]
                for c in norm["columns"]
                if c.get("id") == move_column or c.get("name") == move_column
            )
            reply_cols = [cid]
        elif move_row is not None:
            if not cur_table:
                raise no_data_err
            try:
                norm = op_move_row(cur_table, move_row, at)
            except BadInput as exc:
                raise _stored_ctrl_hint(exc, cur_table, chunk.dc) from exc
            op_reply = f"moved row {move_row}"
            reply_rows = [str(move_row)]
        elif rows is not None:
            if not cur_table:
                raise no_data_err
            try:
                norm = op_insert_rows(cur_table, rows, at, notes=input_notes)
            except BadInput as exc:
                raise _stored_ctrl_hint(exc, cur_table, chunk.dc) from exc
            added = [
                r[1:] for r in table_diff(cur_table, norm)["rows"] if r.startswith("+")
            ]
            op_reply = f"inserted {len(added)} row(s)"
            reply_rows = added
        elif drop_rows is not None:
            if not cur_table:
                raise no_data_err
            try:
                norm = op_drop_rows(cur_table, drop_rows)
            except BadInput as exc:
                raise _stored_ctrl_hint(exc, cur_table, chunk.dc) from exc
            n_dropped = sum(
                1 for r in table_diff(cur_table, norm)["rows"] if r.startswith("-")
            )
            op_reply = f"dropped {n_dropped} row(s)"
        elif sort is not None:
            if not cur_table:
                raise no_data_err
            try:
                norm = op_sort_rows(cur_table, sort)
            except BadInput as exc:
                raise _stored_ctrl_hint(exc, cur_table, chunk.dc) from exc
            op_reply = f"sorted rows by {sort!r}"
        elif footer is not None:
            # footer= (spreadsheet-tables 2): set/replace/clear the
            # aggregate spec on the live grid — ``footer={}`` clears.
            # The reply is the op reply built after evaluate_table below
            # (the rendered footer line before → after): a footer change
            # alters no cell of the derived markdown, so the generic
            # dry-run diff used to claim "no change" for a write that then
            # applied (gr685369).
            if not cur_table:
                raise no_data_err
            try:
                norm = normalize_table({**cur_table, "footer": footer})
            except BadInput as exc:
                raise _stored_ctrl_hint(exc, cur_table, chunk.dc) from exc
        elif caption is not None or regen is not None:
            norm = cur_table or {}
        else:
            raise BadInput(
                "a table chunk's text is derived from its data — pass "
                "find=, cell=, table=, footer=, patch=, toon=, a structure "
                "op, or caption= (not text=)",
                next=f"{render_verb('edit', 'draft', id=chunk.dc, find='old', text='new')}",
            )
        if not norm:
            raise no_data_err
        # Spreadsheet-tables 2 — every write re-evaluates formula columns
        # (dependency order; stored in id form) and recomputes the footer
        # aggregates into footer_values. A declaration-time fault (bad
        # formula syntax, over-budget) refuses; a per-row runtime fault —
        # including a dependency cycle (#CYCLE) or a deleted-column
        # reference (#REF) — is stored as an error marker and named in
        # the reply. Runs BEFORE the base/diff/hash block so the journal
        # and content hash cover the computed cells.
        norm, eval_notes = evaluate_table(norm, declared=declared)
        eval_notes = input_notes + eval_notes
        eval_tail = (
            "; eval: "
            + "; ".join(eval_notes[:8])
            + (f" (+{len(eval_notes) - 8} more)" if len(eval_notes) > 8 else "")
            if eval_notes
            else ""
        )
        if footer is not None:
            # gr685369: the footer line never appears in the derived
            # markdown, so the generic dry-run text diff reports "no
            # change" for a footer edit that the real write then applies.
            # Give footer= the same op reply as the other table ops — the
            # rendered footer line before → after (footer_values are
            # computed by evaluate_table above) — so both the dry run and
            # the write ack show the change. ``none`` marks a side that
            # has no footer line (first spec, or ``footer={}`` clearing).
            _cur_line = table_footer_line(cur_table) if cur_table else None
            _new_line = table_footer_line(norm)
            op_reply = (
                f"before: {_cur_line.removeprefix('footer: ') if _cur_line else 'none'}"
                f"\nafter: {_new_line.removeprefix('footer: ') if _new_line else 'none'}"
            )
        # Spreadsheet-tables 1b: ``base=<hash>`` optimistic guard over the
        # table content (not the chunk-text ``base_sha``) + the bounded
        # ``recent`` journal the guard diffs against. ``touched`` is this
        # edit's own diff, so a concurrent write to cells this op doesn't
        # change doesn't collide (spec §9: "unless the touched cells
        # don't overlap").
        _cur = cur_table if isinstance(cur_table, dict) else {}
        _diff = table_diff(_cur, norm)
        if base is not None:
            check_table_base(
                _cur,
                str(base),
                touched=_diff,
                dc=chunk.dc,
                full=table is not None or toon is not None,
            )
        new_hash = table_content_hash(norm)
        if _diff["cells"] or _diff["rows"] or _diff["cols"]:
            norm = {**norm, "recent": journal_append(_cur, _diff, new_hash)}
        elif _cur.get("recent"):
            norm = {**norm, "recent": _cur["recent"]}
        # Caption: an explicit string (even "") replaces the legend; None
        # keeps the stored one. Derive the markdown from the SAME resolved
        # caption we persist, so clearing a caption drops the ``**…**`` lead
        # line instead of leaving it stranded in the derived text (one-source,
        # no drift — the empty-string clear used to zero meta.caption while the
        # markdown kept the old legend).
        if caption is not None:
            cap = caption.strip() or None
        else:
            cap = cur.get("caption") or recovered_caption or None
        # A legend written THIS edit gets the float-label lint; a stored
        # caption the write didn't touch is not re-nagged.
        cap_hint = (
            _draft_lint.caption_number_hint(chunk_kind="table", caption=caption)
            if caption is not None
            else ""
        )
        md = table_to_markdown(norm, caption=cap)
        mpatch: dict[str, Any] = {"table": norm}
        # Carry a recovered `\label{...}` into `meta.label` (gripe 271129):
        # once this write lands, `chunk.text` is markdown — the anchor no
        # longer sits in raw LaTeX to re-parse, so this is now its only
        # durable home.
        if recovered_label:
            mpatch["label"] = recovered_label
        # The review flag only ever meant "no canonical data was recoverable at
        # import". Once we persist a grid the flag is false, and leaving it set
        # would keep the chunk in every "table-blocked" census forever — the
        # exact symptom of 263197. `meta_patch` shallow-merges (`meta || patch`)
        # and so cannot delete a key; JSON null is enough, since it drops the
        # row out of `meta->>'flag' = 'needs-table-review'` and out of every
        # equality check in code.
        if cur.get("flag") == "needs-table-review":
            mpatch["flag"] = None
        if caption is not None:
            mpatch["caption"] = cap or ""
        if regen is not None:
            mpatch["regen"] = regen
        if dry_mode is not None:
            if op_reply is not None:
                # The 1b ops' own report IS the meaningful preview
                # (changed cells/rows as TOON) — not the GFM diff.
                return Response(
                    body="dry-run — nothing written\n"
                    + self._table_op_reply(
                        chunk.dc,
                        norm,
                        op_reply,
                        rows=reply_rows,
                        cols=reply_cols,
                        new_hash=new_hash,
                        eval_tail=eval_tail,
                    )
                )
            # Same diff/full rendering as the plain text-edit paths — write
            # NOTHING (no edit_text, no meta patch). The metadata side
            # effects folded into ``mpatch`` above ride silently on a real
            # edit_text call; surface them as a one-line note here instead
            # of refusing the whole preview.
            meta_notes = []
            if "flag" in mpatch:
                meta_notes.append("clears the needs-table-review flag")
            if caption is not None:
                meta_notes.append(
                    f"sets caption to {cap!r}" if cap else "clears the caption"
                )
            if regen is not None:
                meta_notes.append("updates regen metadata")
            note = f" (also would: {'; '.join(meta_notes)})" if meta_notes else ""
            return self._render_draft_dry_run(
                chunk.dc,
                chunk.text or "",
                md,
                mode=dry_mode,
                note=note + ctrl_note,
            )
        c = self.store.drafts.edit_text(
            handle, md, base_sha=base_sha, meta_patch=mpatch, expect_table=cas_table
        )
        pin_hint = ""
        if c is not None:
            self._attribute_touch([c.chunk_id])
            self.sync_draft_links(c.ref_id, restamp_chunk_ids={c.chunk_id})
            pin_hint = _draft_lint.pin_hint(
                self.store, c.text or "", chunk.text or "", table=True
            )
        # A whole-grid replace that lands a table over the read budget
        # warns like put does — the plain get on it now refuses, so the
        # ack names the paginated read (gr794781).
        budget_warn = ""
        if table is not None or toon is not None:
            display = table_to_markdown(norm, caption=cap, escape_backslashes=False)
            tail = "\n".join(
                line for line in (table_ids_line(norm), table_footer_line(norm)) if line
            )
            budget_warn = _table_budget_warning(
                (c or chunk).dc, md, f"{display}\n{tail}" if tail else display
            )
        if op_reply is not None:
            return Response(
                body=self._table_op_reply(
                    (c or chunk).dc,
                    norm,
                    op_reply,
                    rows=reply_rows,
                    cols=reply_cols,
                    new_hash=new_hash,
                    eval_tail=eval_tail,
                )
                + label_loss_hint
                + cap_hint
                + budget_warn
                + pin_hint
            )
        n_rows, n_cols = len(norm["rows"]), len(norm["header"])
        extra = f" ({replace_count} replacement(s))" if replace_count else ""
        return Response(
            body=f"edited table {(c or chunk).dc} ({n_rows}×{n_cols}){extra}; "
            f"markdown re-derived{eval_tail}{label_loss_hint}{ctrl_note}{cap_hint}"
            f"{_landed_sha_line(c.text) if c is not None else ''}"
            f"{budget_warn}{pin_hint}"
        )

    def _table_op_reply(
        self,
        dc: str,
        norm: dict[str, Any],
        op_reply: str,
        *,
        rows: list[str] | None,
        cols: list[str] | None,
        new_hash: str,
        eval_tail: str = "",
    ) -> str:
        """The spec-§9 write reply for the 1b ops: the one-line verb
        summary + ``hash:`` (the ``base=`` token for a chained edit) +
        the new TOON — filtered to the touched part once the table is
        past the large-table threshold. ``eval_tail`` carries the
        spreadsheet-tables 2 formula warnings (#REF/#CYCLE) so a
        structure op's reply can't drop them (a drop_column that
        orphans a formula must still say so)."""
        body = f"{op_reply}; hash: {new_hash}{eval_tail}"
        footer_line = table_footer_line(norm)
        if footer_line:
            body += "\n" + footer_line
        n = len(norm.get("rows") or [])
        if rows is None and cols is None and n > REPLY_ROW_CAP:
            sel = [rm["id"] for rm in (norm.get("rowmeta") or [])[:20]]
            return (
                body
                + "\n"
                + table_toon(norm, rows=sel)
                + f"\n… {n} rows — {render_verb('get', 'draft', id=str(dc), view='toon')}"
                " for the rest"
            )
        try:
            return body + "\n" + table_toon(norm, rows=rows, cols=cols)
        except BadInput:
            # A reply filter naming an id the op just dropped (drop_rows)
            # must not sink the write's ack — fall back to the plain grid.
            return body + "\n" + table_toon(norm)

    def _persist_minted_table_ids(
        self, handle: str, cur: dict[str, Any], table: dict[str, Any]
    ) -> None:
        """Persist a lazily-minted pre-schema table — canonical
        ``meta.table`` + re-derived text (plain GFM; ``get`` appends the
        new ``ids:`` line from meta at read time), the stale
        ``needs-table-review`` flag cleared. Used when a legacy
        ``{header, rows}`` table mints ids on an edit that then refuses
        (``cell=`` naming no id, a zero-match find/sub): the refusal's
        ``options=``/``get`` hints must be true once it lands."""
        md = table_to_markdown(table, caption=cur.get("caption") or None)
        patch: dict[str, Any] = {"table": table}
        if cur.get("flag") == "needs-table-review":
            patch["flag"] = None
        c = self.store.drafts.edit_text(
            handle, md, meta_patch=patch, expect_table=cur.get("table")
        )
        if c is not None:
            self._attribute_touch([c.chunk_id])
            self.sync_draft_links(c.ref_id, restamp_chunk_ids={c.chunk_id})

    def _edit_latex_table_in_place(
        self,
        handle: str,
        chunk: Any,
        *,
        cur_table: dict[str, Any],
        find: str | None,
        sub: dict[str, Any] | str | None,
        text: str | None,
        caption: str | None,
        regen: dict[str, Any] | None,
        base_sha: str | None,
        dry_mode: str | None = None,
        recovered_label: str | None = None,
        label_loss_hint: str = "",
    ) -> Response:
        """``find=``/``sub=`` on a LaTeX-sourced table chunk
        (gripe 271129) — patch the raw LaTeX `chunk.text` in place via
        :func:`~precis.utils.table_data.patch_latex_table_text` instead of
        re-deriving markdown from the parsed grid. ``meta.table`` is
        deliberately never written here: the chunk stays LaTeX-sourced, so
        the read path (:func:`~precis.utils.table_data.table_payload`)
        keeps re-parsing the (now-patched) raw text — promoting the parsed
        grid to canonical would freeze in its lossy corners (a
        ``\\multicolumn`` row's value at the wrong column) as the
        thereafter-authoritative data. The ``needs-table-review`` flag is
        left exactly as-is for the same reason: no canonical grid was
        actually persisted.

        ``recovered_label`` (from :func:`~precis.utils.table_data.parse_latex_table`,
        threaded through by the caller) IS persisted, into ``meta.label`` —
        the raw ``\\label{}`` command survives this patch untouched either
        way (only the row/cell area is ever rewritten), but a durable
        ``meta.label`` gives the anchor a queryable home that doesn't
        depend on re-parsing raw text every read (gripe 271129).
        ``label_loss_hint`` rides along on the response body when the
        caller couldn't confidently recover a label that the raw text
        visibly has.

        ``caption=``/``regen=`` don't apply here — see the refusal below —
        since patching `meta` alone wouldn't be read back (the fallback
        recovery path re-derives caption from `\\caption{}` in the text
        itself, not from `meta.caption`).

        ``dry_mode`` renders the diff/full preview of ``new_raw`` and
        writes nothing — no metadata is ever touched on this path anyway,
        so no extra note is needed (gr273955 residual)."""
        if caption is not None or regen is not None:
            selector = "find" if find is not None else "sub"
            raise BadInput(
                "caption=/regen= don't apply together with a "
                "cell=/find=/sub= edit on this LaTeX-sourced table chunk "
                "— meta.table is never written here, so they wouldn't be "
                "read back",
                next=(
                    f"{render_verb('edit', 'draft', id=chunk.dc, **{selector: f'<{selector}>'})}  "
                    "# then set caption=/regen= in a separate call, or "
                    "pass table={…} to replace the whole chunk with "
                    "canonical data"
                ),
            )
        raw = chunk.text or ""
        replace_count: int | None = None
        if find is not None:
            if not find:
                raise BadInput(
                    "find= must be a non-empty string (the exact cell text to locate)",
                    next=f"{render_verb('edit', 'draft', id=chunk.dc, find='old', text='new')}",
                )
            if text is None:
                raise BadInput(
                    "find-replace requires text= (the replacement "
                    "value; pass '' to blank the matched cell content)",
                    next=f"{render_verb('edit', 'draft', id=chunk.dc, find=find, text='')}",
                )
            # Literal find ⇒ literal replace. `subn` treats a str
            # replacement as a *template*, so an unescaped `\cite{…}`
            # or `$\sim$` raises re.error ("bad escape \\c"/"\\s") and a
            # `\1` would silently interpolate a group. Escaping the
            # backslashes makes the template emit the text verbatim —
            # the regex sibling (`sub=`) keeps backreferences by design.
            pattern_src = re.escape(find)
            replacement = str(text).replace("\\", "\\\\")
        else:
            assert sub is not None
            f, r, flags = self._parse_sub_expr(sub)
            prefix = "".join(f"(?{c})" for c in flags if c in "is")
            pattern_src, replacement = prefix + f, r
        try:
            rx = re.compile(pattern_src)
        except re.error as exc:
            raise BadInput(
                f"invalid regex {pattern_src!r}: {exc}",
                next="fix the regex named above (or edit with a literal "
                'find= — no escaping needed): create {"path": "draft/edit", "id": "<chunk>", "find": "old", "text": "new"}',
            ) from exc
        try:
            new_raw, replace_count = patch_latex_table_text(raw, rx, replacement)
        except re.error as exc:
            # Only reachable from sub=, whose replacement stays a live
            # template; a literal find= is escaped above.
            raise BadInput(
                f"invalid replacement template {replacement!r}: {exc} — "
                "in sub= the replacement is a regex template, so a "
                "backslash starts an escape (\\1 is a group). Double it "
                "(\\\\cite) to emit a literal backslash.",
                next=f"{render_verb('edit', 'draft', id=chunk.dc, find='old', text='new')}"
                "  # literal, no escaping needed",
            ) from exc
        if replace_count == 0:
            shown = find if find is not None else pattern_src
            raise BadInput(
                f"no cell, caption or note matches /{shown}/ in "
                f"{chunk.dc} — nothing replaced, the table was left "
                "unchanged.",
                next=f"{render_verb('get', 'draft', id=chunk.dc)}",
            )
        if dry_mode is not None:
            return self._render_draft_dry_run(chunk.dc, raw, new_raw, mode=dry_mode)
        meta_patch = {"label": recovered_label} if recovered_label else None
        c = self.store.drafts.edit_text(
            handle, new_raw, base_sha=base_sha, meta_patch=meta_patch
        )
        if c is not None:
            self._attribute_touch([c.chunk_id])
            self.sync_draft_links(c.ref_id, restamp_chunk_ids={c.chunk_id})
        extra = f" ({replace_count} replacement(s))" if replace_count else ""
        return Response(
            body=f"edited table {(c or chunk).dc}{extra}; patched the raw "
            "LaTeX in place — label/rules/multicolumn spans/spacing "
            f"untouched{label_loss_hint}"
            f"{_landed_sha_line(c.text) if c is not None else ''}"
            + (
                _draft_lint.pin_hint(self.store, c.text or "", raw, table=True)
                if c
                else ""
            )
        )

    def _resolve_project(self, project: str | int) -> int:
        raw = str(project).strip()
        raw = raw.split(":", 1)[1] if raw.startswith("todo:") else raw
        try:
            pid = int(raw)
        except ValueError as exc:
            raise BadInput(
                f"project must be a todo id, got {project!r}",
                next="project=<int todo id>",
            ) from exc
        ref = self.store.get_ref(kind="todo", id=pid)
        if ref is None:
            raise NotFound(
                f"project todo {pid} not found",
                next='search {"t": "todo", "view": "projects"} lists project todos',
            )
        return ref.id

    def _render_by_project(self, project: str | int) -> Response:
        """``get(kind='draft', project=…)`` — the draft(s) bound to a
        project todo via the ``draft-of`` link (``create_draft()`` mints
        it 1:1 at creation). One bound draft → its outline (same shape as
        ``get(kind='draft', id='<slug>')``); several → a listing; none →
        ``NotFound`` (mirrors ``_resolve_project``'s "project not found")."""
        pid = self._resolve_project(project)
        links = self.store.links_for(pid, direction="in", relation="draft-of")
        refs = []
        for link in links:
            ref = self.store.get_ref(kind="draft", id=link.src_ref_id)
            if ref is not None:
                refs.append(ref)
        if not refs:
            raise NotFound(
                f"no draft bound to project {pid} (draft-of link)",
                next=f"{render_verb('put', 'draft', id='<slug>', title='…', project=pid)}",
            )
        if len(refs) == 1:
            ref = refs[0]
            return self._render_outline(str(ref.slug or ref.id), ref)
        lines = [f"{len(refs)} draft(s) bound to project {pid}:\n"]
        for ref in refs:
            lines.append(f"- {ref.slug or ref.id}: {ref.title}")
        return Response(body="\n".join(lines))

    def _render_list(self) -> Response:
        return render_slug_ref_list(
            self.store,
            kind="draft",
            label_plural="draft(s)",
            empty_body='no drafts yet — create {"path": "draft/put", "id": "…", "project": "<todo>"}',
        )

    #: Default row cap on the default outline (``_render_outline``). The
    #: outline's job is shape; past a few hundred chunk rows it stops
    #: being a map and becomes noise — dr42995's 9.7k-chunk outline ran
    #: to ~842 KB, too big to scan for sections (gr514404). Overflow
    #: rows stay reachable via ``args={'page':…,'page_size':…}`` paging,
    #: ``view='toc'`` for the heading skeleton, or a ``dc<heading>``
    #: subtree read.
    _OUTLINE_ROW_CAP: ClassVar[int] = 500

    def _render_outline(
        self,
        slug: str,
        ref: Any,
        args: dict[str, Any] | None = None,
        *,
        root_handle: str | None = None,
    ) -> Response:
        chunks = self.store.drafts.reading_order(ref.id)
        scope_root: Any | None = None
        base_depth = 0
        if root_handle is not None:
            scope_root = self.store.drafts.get_draft_chunk(root_handle)
            if scope_root is None:
                raise NotFound(
                    f"draft chunk {root_handle!r} not found",
                    next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists '
                    "live chunk handles",
                )
            idx = next(
                (i for i, c in enumerate(chunks) if c.chunk_id == scope_root.chunk_id),
                None,
            )
            if idx is None:
                raise NotFound(
                    f"draft chunk {scope_root.dc} is retired — it is not part "
                    "of the draft's live tree",
                    next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists '
                    "live chunk handles",
                )
            base_depth = chunks[idx].depth
            scoped = [chunks[idx]]
            for c in chunks[idx + 1 :]:
                if c.depth <= base_depth:
                    break
                scoped.append(c)
            chunks = scoped
        # Per-block gloss preference: the llm-v1 summary, else the keyword
        # set, else the truncated first line. Lets the outline read as
        # *meaning* once the summarize/keyword workers have run, degrading
        # to the raw-text peek for blocks they haven't reached yet.
        views = self.store.drafts.block_views(ref.id)
        n = len(chunks)
        if scope_root is not None:
            lines = [
                f"# {scope_root.dc}: {scope_root.text}  ({slug}) — "
                f"{n} chunk{'' if n == 1 else 's'}\n"
            ]
        else:
            lines = [f"# {ref.title}  ({slug}) — {n} chunk{'' if n == 1 else 's'}\n"]
        # A list is one outline row, not one row per bullet: a survey whose
        # sections are bullet lists runs to thousands of items, and the
        # outline's job is shape. The row carries the item count and the
        # first item heads; ``get(kind='draft', id='dc<container>')``
        # renders the items in full.
        collapsed = 0
        skip_below: int | None = None
        rows: list[str] = []
        heading_rows: list[str] = []
        for c in chunks:
            if skip_below is not None:
                if c.depth > skip_below:
                    continue
                skip_below = None
            v = views.get(c.dc, {})
            gloss = v.get("summary") or v.get("keywords") or ""
            if not gloss:
                gloss = c.text.splitlines()[0] if c.text else ""
            if c.chunk_kind in ("ulist", "olist"):
                skip_below = c.depth
                collapsed += 1
                gloss = _list_gloss(chunks, c)
            # Flatten to one line: split() drops every whitespace run —
            # spaces, tabs, \n, \r — so a multi-line gloss stays on a single
            # outline row. No length cap: show the full gloss.
            gloss = " ".join(gloss.split())
            cell = c.dc
            if sz := size_cell(len((c.text or "").encode("utf-8"))):
                cell = f"{c.dc}\t{sz}"
            row_line = (
                f"{'  ' * (c.depth - base_depth)}{cell}  [{c.chunk_kind}] {gloss}"
            )
            rows.append(row_line)
            if c.chunk_kind == "heading":
                heading_rows.append(row_line)

        # Slice window: canonical page/page_size; limit → page_size and
        # offset → an absolute row index stay as one-release aliases
        # announced on the interpreted: line (gr514469).
        offset, size, readings = slice_window(
            args, where='get {"path": "draft/get"}', coerce=True
        )
        if size is not None and size < 1:
            raise BadInput(
                f"args page_size must be ≥ 1, got {size}",
                next='get {"path": "draft/get", "id": "<slug>", "page_size": 200}',
            )
        cap = size if size is not None else self._OUTLINE_ROW_CAP
        shown = rows[offset : offset + cap]
        lines.extend(shown)
        withheld = len(rows) - offset - len(shown)
        if not shown and rows:
            lines.append(f"(no outline rows at offset {offset} — {len(rows)} total)")
        elif offset or withheld:
            span = f"rows {offset + 1}–{offset + len(shown)} of {len(rows)}"
            nxt = ""
            if withheld:
                nxt_off = offset + len(shown)
                nxt_args = (
                    {"page": nxt_off // cap + 1, "page_size": cap}
                    if nxt_off % cap == 0
                    else {"offset": nxt_off, "limit": cap}
                )
                nxt = f" — next: {render_verb('get', 'draft', id=slug, args=nxt_args)}"
            lines.append(
                f"\n({span}{nxt} · view='toc' for the heading skeleton · "
                "id='dc<heading>' reads one section)"
            )
        if collapsed:
            lines.append(
                f"\n({collapsed} list{'' if collapsed == 1 else 's'} collapsed — "
                'get {"path": "draft/get", "id": "dc<container>"} renders its items in full)'
            )
        lines.extend(self._cite_gap_lines(ref))
        lines.extend(self._work_lines(ref.id))
        lines.extend(
            self._hygiene_lines(ref.id, chunks, title=getattr(ref, "title", None))
        )
        flat_body = "\n".join(lines)
        # Fit by structure, not by cutting (gr537833): an un-sliced outline
        # that can't fit the context cap renders one level deep instead —
        # the scope's direct children, each row a ``~dc<N>`` selector with
        # its subtree size and sub-heading count. An explicit slice
        # (offset/limit/page) is an addressed part-read and stays flat.
        context_cap = result_context_cap()
        if (
            context_cap
            and body_bytes(flat_body) > context_cap
            and size is None
            and not offset
        ):
            return self._render_level_outline(
                slug, ref, chunks, views, scope_root=scope_root, readings=readings
            )
        return interpreted(
            Response(
                body=flat_body,
                # Over cap the body is itself the map: the fitter shows
                # the leading rows, this heading skeleton is the outline
                # of what was cut (already in hand — no extra read), and
                # the hint names the row-window continuation.
                budget_outline="\n".join(heading_rows) or None,
                result_budget_hint=(
                    f"{render_verb('get', 'draft', id=slug, offset='<row>')}"
                    " continues the outline · "
                    f"{render_verb('get', 'draft', id=slug, view='toc')} is the "
                    "heading skeleton"
                ),
            ),
            readings,
        )

    #: Footer budget on the level map: the work/hygiene tail is truncated
    #: to this many lines plus a ``+N more`` pointer so a long footer
    #: can't push the map itself over the context cap.
    _LEVEL_FOOTER_LINES: ClassVar[int] = 6

    def _render_level_outline(
        self,
        slug: str,
        ref: Any,
        chunks: list[Any],
        views: dict[str, dict[str, str]],
        *,
        scope_root: Any | None,
        readings: Sequence[str] = (),
    ) -> Response:
        """One level of the outline when the flat render can't fit:
        the scope's direct children, one row each — an expandable child
        carries ``~dc<N>`` + subtree size + nested-heading count. A
        single-child chain (the common title-only root) auto-descends so
        the first call already shows the sections. When one row per
        child still can't fit, leaf runs coalesce to ``dc<A>-0..K``
        window rows sized so the inline read they name also fits, then
        sibling runs merge to ``N headings, X kB, expand ~dc<N>`` rows,
        and a final row-prefix trim guarantees the result never goes
        over the context cap."""
        context_cap = result_context_cap()

        # Auto-descend a one-child chain: a draft whose only top-level
        # chunk is the title heading shows the title's children — the
        # actual sections — rather than one row re-naming the title.
        parent = scope_root.chunk_id if scope_root is not None else None
        idxs = [i for i, c in enumerate(chunks) if c.parent_chunk_id == parent]
        descended: Any | None = None
        while len(idxs) == 1:
            kids = [
                k
                for k, c in enumerate(chunks)
                if c.parent_chunk_id == chunks[idxs[0]].chunk_id
            ]
            if not kids:
                break
            descended = chunks[idxs[0]]
            idxs = kids

        # (start, end, nested-heading count, subtree bytes) per child —
        # a child's subtree is the contiguous reading-order run until the
        # next sibling at this level.
        spans: list[tuple[int, int, int, int]] = []
        for pos, i in enumerate(idxs):
            end = idxs[pos + 1] if pos + 1 < len(idxs) else len(chunks)
            heads = sum(1 for c in chunks[i + 1 : end] if c.chunk_kind == "heading")
            nbytes = sum(len((c.text or "").encode("utf-8")) for c in chunks[i:end])
            spans.append((i, end, heads, nbytes))

        def _summary(c: Any) -> str:
            v = views.get(c.dc, {})
            g = v.get("summary") or v.get("keywords") or ""
            if not g:
                g = c.text.splitlines()[0] if c.text else ""
            if c.chunk_kind in ("ulist", "olist"):
                g = _list_gloss(chunks, c)
            return " ".join(g.split())

        def _row(pos: int) -> str:
            i, end, heads, nbytes = spans[pos]
            c = chunks[i]
            handle = f"~{c.dc}" if end - i > 1 else c.dc
            if sz := size_cell(nbytes):
                handle += f"\t{sz}"
            sub = (
                f" · {heads} nested heading{'' if heads == 1 else 's'}" if heads else ""
            )
            return f"{handle}  [{c.chunk_kind}] {_summary(c)}{sub}"

        def _plain(pos: int) -> bool:
            i, _end, heads, _nb = spans[pos]
            return chunks[i].chunk_kind != "heading" and not heads

        def _window_rows(pos: int, last: int, out: list[str]) -> None:
            """Coalesced leaf run → one ``dc<A>-0..K`` row per
            cap-fitting window: the inline read a row names must itself
            fit the context cap, so a long run splits where the
            accumulated subtree bytes (plus ~96 B/chunk of
            ``dc … sha:`` render overhead and a 256 B headroom for the
            window read's own trailing hints) would cross it."""
            win_cap = max(1024, context_cap - 256)
            k = pos
            while k <= last:
                cost = 0
                j = k
                while j <= last:
                    add = spans[j][3] + 96 * (spans[j][1] - spans[j][0])
                    if j > k and cost + add > win_cap:
                        break
                    cost += add
                    j += 1
                span = spans[j - 1][1] - spans[k][0]
                cell = f"{chunks[spans[k][0]].dc}-0..{span - 1}"
                nb = sum(spans[m][3] for m in range(k, j))
                if sz := size_cell(nb):
                    cell += f"\t{sz}"
                out.append(f"{cell}  {span} chunks")
                k = j

        def _merge_rows(pos: int, last: int, out: list[str]) -> None:
            """Run of expandable siblings → ``N headings, X kB, expand
            ~dc<N>`` rows of at most 8 members — the last-resort
            compression when one row per child still can't fit."""
            k = pos
            while k <= last:
                j = min(k + 8, last + 1)
                if j - k == 1:
                    out.append(_row(k))
                    k = j
                    continue
                first = chunks[spans[k][0]]
                tail = chunks[spans[j - 1][0]]
                nb = sum(spans[m][3] for m in range(k, j))
                word = (
                    "headings"
                    if all(
                        chunks[spans[m][0]].chunk_kind == "heading" for m in range(k, j)
                    )
                    else "chunks"
                )
                sz = size_cell(nb)
                out.append(
                    f"{first.dc}–{tail.dc}  {j - k} {word}"
                    f"{', ' + sz if sz else ''} — expand ~{first.dc}"
                )
                k = j

        def _rows(mode: str) -> list[str]:
            out: list[str] = []
            pos = 0
            while pos < len(spans):
                if mode != "each" and _plain(pos):
                    last = pos
                    while last + 1 < len(spans) and _plain(last + 1):
                        last += 1
                    if last > pos:
                        _window_rows(pos, last, out)
                        pos = last + 1
                        continue
                elif mode == "merge" and not _plain(pos):
                    last = pos
                    while last + 1 < len(spans) and not _plain(last + 1):
                        last += 1
                    _merge_rows(pos, last, out)
                    pos = last + 1
                    continue
                out.append(_row(pos))
                pos += 1
            return out

        n = len(chunks)
        scope = (
            f"{scope_root.dc}: {scope_root.text}"
            if scope_root is not None
            else f"{ref.title}  ({slug})"
        )
        head = f"# {scope} — {n} chunk{'' if n == 1 else 's'}, top-level map\n"
        if descended is not None:
            head += (
                f"({descended.dc} is the single root — the map shows its children)\n"
            )
        foot = [
            *self._cite_gap_lines(ref),
            *self._work_lines(ref.id),
            *self._hygiene_lines(ref.id, chunks, title=getattr(ref, "title", None)),
        ]
        if len(foot) > self._LEVEL_FOOTER_LINES:
            foot = [
                *foot[: self._LEVEL_FOOTER_LINES],
                f"(+{len(foot) - self._LEVEL_FOOTER_LINES} more — "
                f"{render_verb('get', 'draft', id=slug, view='hygiene')} lists "
                'every hygiene item; get {"path": "todo/get", "id": "<id>"} reads a '
                "work item)",
            ]
        foot.append(
            f"\n(expand a section: {render_verb('get', 'draft', id=f'{slug}~dc<N>', view='outline')}"
            " · a 'dc<N>-0..K' row reads that window "
            "inline — already sized to fit · every heading: view='toc')"
        )

        def _over(body: str) -> bool:
            return bool(context_cap) and body_bytes(body) > context_cap

        def _assemble(rows: list[str]) -> str:
            return "\n".join([head, *(rows or ["(no sub-chunks)"]), *foot])

        rows = _rows("each")
        body = _assemble(rows)
        if _over(body):
            rows = _rows("windows")
            body = _assemble(rows)
        if _over(body):
            rows = _rows("merge")
            body = _assemble(rows)
        if _over(body) and rows:
            # Never emit over the cap: keep the longest leading run of
            # map rows that leaves room for the overflow line.
            keep = len(rows)
            while keep:
                keep -= 1
                trail = [
                    *rows[:keep],
                    f"(+{len(rows) - keep} more map rows — view='toc' "
                    "lists every heading)",
                ]
                body = _assemble(trail)
                if not _over(body):
                    rows = trail
                    break
            else:
                rows = []
        if _over(body):
            # Pathological (head + footer alone can't fit): the scope
            # line plus the two pointers is the smallest honest map.
            body = "\n".join(
                [
                    head,
                    f"(map does not fit — {render_verb('get', 'draft', id=slug, view='toc')}"
                    f" lists every heading · {render_verb('get', 'draft', id=f'{slug}~dc<N>', view='outline')}"
                    f" expands one "
                    "section)",
                ]
            )
        return interpreted(
            Response(
                body=body,
                budget_outline="\n".join(rows) or None,
                result_budget_hint=(
                    f"{render_verb('get', 'draft', id=f'{slug}~dc<N>', view='outline')} "
                    "expands one section"
                ),
            ),
            readings,
        )

    def _render_scoped_outline(
        self, handle: str, args: dict[str, Any] | None = None
    ) -> Response:
        """``id='dc<chunk>', view='outline'`` — also reached as
        ``id='<slug>~dc<chunk>', view='outline'`` — the subtree's outline:
        flat when it fits, the level map when it doesn't."""
        if handle_registry.parse_relative(handle) is not None:
            raise BadInput(
                "an outline scopes one chunk, not a window/relative "
                f"address ({handle!r})",
                next='get {"path": "draft/get", "id": "dc<heading>", "view": "outline"}',
            )
        chunk = self.store.drafts.get_draft_chunk(handle)
        if chunk is None:
            raise NotFound(
                f"draft chunk {handle!r} not found",
                next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists '
                "live chunk handles",
            )
        ref = self.store.get_ref(kind="draft", id=chunk.ref_id)
        if ref is None:
            raise NotFound(
                f"draft chunk {chunk.dc}'s draft is gone",
                next='get {"path": "draft/get"} lists live drafts',
            )
        return self._render_outline(
            str(ref.slug or ref.id), ref, args, root_handle=chunk.dc
        )

    def _hygiene_lines(
        self,
        ref_id: int,
        chunks: list[Any],
        *,
        elide: bool = True,
        title: str | None = None,
        ai_contributions_present: bool | None = None,
    ) -> list[str]:
        """Whole-draft specificity debt, surfaced on every ``get`` — not
        just a fresh write — so a legacy/bulk-authored draft that never
        passed through an incremental ``put``/``edit`` still gets flagged.
        Five checks, all advisory (never blocking):

        * **undefined abbreviations** — acronym-shaped tokens anywhere in
          the draft with no glossary ``term``/inline definition/silence.
          ``undefined_abbrevs`` normally scopes to one write's new text;
          passing it the whole draft surfaces everything a legacy draft
          never got hinted about.
        * **authored abbreviation definitions** — a hand-written
          ``long form (SHORT)`` for a glossary term, which the export's
          own first-use expansion would print again as a second
          definition (gr725250) — see
          :func:`~precis.draft.lint.authored_abbrev_hint`. With
          ``elide=True`` the line caps at 8 entries and points at
          ``view='hygiene'`` for the rest.
        * **whole-paper citations** — ``[pa<id>]``/``[pk<id>]`` (no chunk)
          anywhere in the draft, with the ``dc<id>`` they live in so
          they're locatable.
        * **badly-postured cited claim hubs** — a hub this draft cites
          outbound (``[fi<id>]``, via the same ``cites`` edges
          :func:`~precis.nanopub.overview.draft_cited_hub_ids` reads)
          that is ``refuted`` (every judged edge came back negative —
          :func:`~precis.handlers.finding.is_refuted`), ``disputed`` (a
          live ``contradicts`` edge), or ``drifted`` (reworded out from
          under its frozen string) — see :meth:`_hygiene_hub_posture_lines`.
          gr263023: default finding search deliberately keeps such hubs
          visible rather than filtering them out, so this is the
          cite-time backstop — a writer sees the signal without leaving
          the draft.
        * **one-word byline authors** — a cited ``paper`` whose byline
          holds a single-token author name (gr732612); this cite-time
          line is the only signal — see :meth:`_hygiene_mononym_line`.
        * **dead or merged chunk pins** — a ``pc<id>`` chunk token (a
          ``[fi<id>>pc<id>]`` pin or a bare ``[pc<id>]`` cite) whose chunk
          vanished under a merge's id re-mint: either it redirects
          through ``chunk_supersede`` (re-pin the new handle) or it
          resolves to nothing — nothing else in the surface says the pin
          is dead (gr690836 item 5) — see :meth:`_hygiene_dead_pin_lines`.
        * **drifted cites** — a ``cites`` edge whose pinned hub version
          (``cited_pub_id``/``cited_title``, ``handlers/draft.py::
          sync_draft_links``) no longer matches the hub's live version —
          the hub was reworded since this passage's prose was written
          against it, so the paraphrase may no longer match what the hub
          says today (docs/backlog/cite-pins-hub-version.md). See
          :meth:`_hygiene_drift_lines`. Distinct from the ``drifted``
          posture flag above, which only fires post-publication; this
          fires on a ``candidate`` hub too, which is exactly when rewords
          happen.

        A sixth, informational-only line (never a ``⚠``) scoreboards how
        many of the draft's cited passages have a Taproot claim hub
        available to cite instead — see :meth:`_taproot_hub_scoreboard`.

        A seventh line — DOI completeness/validity over the same cited
        papers (gr690484), advisory
        only — see :meth:`_hygiene_doi_line`.

        An eighth line — cited papers whose byline never came from
        Crossref despite carrying a DOI, advisory only — see
        :meth:`_hygiene_author_source_line`. Both share one batched
        identifier/ref fetch done here.

        A ninth line — house-style violations (em-dash, bold/italic
        markup, ``--``) in prose chunks and figure captions, with per-rule
        counts and example ``dc`` handles; advisory only — see
        :meth:`_hygiene_house_style_lines`.

        A tenth line — figure chunks whose render is pending, stale or
        recorded-failed (gr592765); a broken recipe would otherwise
        surface only inside the ``draft_export`` job — see
        :meth:`_hygiene_figure_lines`.

        An eleventh line — figure/table captions opening with their own
        "Figure N."/"Table N." label, which the exporters' auto-numbering
        prints doubled (gr592852) — see :meth:`_hygiene_caption_lines`.

        A twelfth line — sentences that open with a known lowercase
        identifier (a glossary ``term`` short or a built-in), which reads
        as a typo at line start and has no emphasis rescue under house
        style (gr592934) — see :meth:`_hygiene_sentence_start_lines`.

        A thirteenth line — only on a draft that carries record handles an
        export would link: an unset ``PRECIS_WEB_BASE_URL`` leaves every
        dev/collaborator link path-only (gr592892) — see
        :meth:`_hygiene_link_origin_lines`.

        ``elide=True`` (the outline footer's default) truncates each list to
        8 entries with a "``+N more``" tail and points at
        ``view='hygiene'`` for the rest. ``elide=False``
        (``get(view='hygiene')``) prints every entry — gr192827 item 9: an
        agent clearing 65 undefined abbreviations shouldn't need ~4
        paginated outline round-trips to see the next alphabetical batch.
        """
        out: list[str] = []
        # A ``code`` chunk's payload is verbatim source — no hygiene check
        # reads inside it (gr592769): no abbrev, cite or house-style scan.
        text = "\n\n".join(c.text for c in chunks if c.text and c.chunk_kind != "code")
        limit = 8 if elide else None

        undefined = self.store.drafts.undefined_abbrevs(ref_id, text)
        if undefined:
            shown = ", ".join(undefined if limit is None else undefined[:limit])
            tail = (
                f" (+{len(undefined) - limit} more — see "
                'get {"path": "draft/get", "id": "<slug>", "view": "hygiene"} for the full list)'
                if limit is not None and len(undefined) > limit
                else ""
            )
            out.append(
                f"⚠ {len(undefined)} undefined abbreviation(s): {shown}{tail}. "
                'create {"path": "draft/put", "chunk_kind": "term", "text": "<expansion>", "meta": {"short": "<ABBR>"}}'
                " to define, or "
                'create {"path": "draft/edit", "not_abbrev": ["<ABBR>"]} to silence.'
            )

        from precis.utils.abbreviations import find as find_abbrev_definitions

        term_shorts = self.store.drafts.draft_term_shorts(ref_id)
        authored = [
            f"{c.dc}:{short}"
            for c in chunks
            if c.text and c.chunk_kind not in {"code", "term"}
            for short in find_abbrev_definitions(c.text)
            if short in term_shorts
        ]
        if authored:
            shown_authored = authored if limit is None else authored[:limit]
            hint = _draft_lint.authored_abbrev_hint(shown_authored).strip()
            if limit is not None and len(authored) > limit:
                hint += ' More entries: get {"path": "draft/get", "id": "<slug>", "view": "hygiene"}.'
            out.append(hint)

        whole_pairs: list[tuple[Any, str]] = []
        for c in chunks:
            if not c.text or c.chunk_kind == "code":
                continue
            for bare in _draft_lint.find_whole_ref_citations(c.text):
                whole_pairs.append((c.dc, bare))
        # A bare [pa<id>] naming a live whole-record cite (typed
        # software/dataset, zero body chunks — gr514384) is exempt:
        # there is no passage to drill to, so listing it would train
        # authors to ignore the whole-paper line.
        record_bares = record_cite_handles(
            self.store, [bare for _dc, bare in whole_pairs]
        )
        whole_refs = [
            f"{dc}:[{bare}]" for dc, bare in whole_pairs if bare not in record_bares
        ]
        if whole_refs:
            shown = ", ".join(whole_refs if limit is None else whole_refs[:limit])
            tail = (
                f" (+{len(whole_refs) - limit} more — see "
                'get {"path": "draft/get", "id": "<slug>", "view": "hygiene"} for the full list)'
                if limit is not None and len(whole_refs) > limit
                else ""
            )
            out.append(
                f"⚠ {len(whole_refs)} whole-paper (non-chunk) citation(s): "
                f"{shown}{tail}. Drill to the supporting chunk when "
                'precision matters — [pc<id>] via search {"t": "paper"} '
                'or get {"path": "paper/get", "id": "<slug>~lo..hi", "view": "toc"}.'
            )

        out.extend(self._hygiene_dead_pin_lines(chunks, limit=limit))

        hub_posture = self._hygiene_hub_posture_lines(ref_id, limit=limit)
        out.extend(hub_posture)

        out.extend(self._hygiene_drift_lines(ref_id, limit=limit))
        out.extend(self._hygiene_condition_lines(ref_id, limit=limit))

        # A figure caption's ``Reproduced from [pc…]`` credits an image's
        # source; it is not a claim, so no hub can stand in for it. Those
        # pointers still need a DOI in the bibliography, so they feed the
        # DOI line below but not the hub scoreboard.
        claim_ref_ids = self._cited_paper_ref_ids(
            [c for c in chunks if c.chunk_kind not in ("figure", "code")]
        )
        caption_ref_ids = self._cited_paper_ref_ids(
            [c for c in chunks if c.chunk_kind == "figure"]
        )
        cited_ref_ids = claim_ref_ids + caption_ref_ids

        grounded, total = self._taproot_hub_scoreboard(claim_ref_ids)
        if grounded:
            out.append(
                f"ℹ taproot: {grounded} of {total} cited passages have a "
                "claim hub available; cite [pub_id] to use it."
            )

        distinct_ids = sorted(set(cited_ref_ids))
        if distinct_ids:
            identifiers = self.store.identifiers_for_refs(distinct_ids)
            refs_by_id = self.store.fetch_refs_by_ids(distinct_ids)
            doi_line = self._hygiene_doi_line(distinct_ids, identifiers, refs_by_id)
            if doi_line:
                out.append(doi_line)
            authors_line = self._hygiene_author_source_line(
                distinct_ids, identifiers, refs_by_id, limit=limit
            )
            if authors_line:
                out.append(authors_line)
            completeness_line = self._hygiene_record_completeness_line(
                distinct_ids, identifiers, refs_by_id, limit=limit
            )
            if completeness_line:
                out.append(completeness_line)
            mononym_line = self._hygiene_mononym_line(
                distinct_ids, refs_by_id, limit=limit
            )
            if mononym_line:
                out.append(mononym_line)

        out.extend(self._hygiene_house_style_lines(chunks, clear_line=not elide))

        out.extend(self._hygiene_sentence_start_lines(ref_id, chunks, limit=limit))

        out.extend(self._hygiene_figure_lines(chunks, limit=limit))

        out.extend(self._hygiene_caption_lines(chunks, limit=limit))

        out.extend(self._hygiene_link_origin_lines(text))

        # gr725421: a draft with no "AI contributions" section still
        # exports with one — the export generates it. Informational only,
        # and only on the full ``view='hygiene'`` report (``elide=False``):
        # nearly every draft lacks the section, so a footer line on every
        # ``get`` would be noise. The check is manuscript-wide: a subtree
        # report passes ``ai_contributions_present`` computed over the
        # whole draft, or a section authored elsewhere would read as
        # missing (gr725421 review).
        from precis.export import walker as _export_walker

        if not elide and not (
            ai_contributions_present
            if ai_contributions_present is not None
            else _export_walker.has_ai_contributions(chunks, title)
        ):
            out.append(
                'ℹ no "AI contributions" section — every export '
                "generates one; add a top-level heading of that name to "
                "write your own (precis-ai-contributions-help)."
            )

        if not out:
            return []
        return ["", "## Hygiene", *out]

    @staticmethod
    def _hygiene_house_style_lines(chunks: list[Any], *, clear_line: bool) -> list[str]:
        """House-style line (``utils/house_style.py``): per-rule counts plus
        up to 5 example ``dc<id>`` handles. Prose chunk kinds plus figure
        captions only; tables, equations, code and terms are skipped. An
        all-clear line is emitted only when ``clear_line`` (the full
        ``view='hygiene'`` report), so a clean outline stays footer-free."""
        from precis.utils.house_style import EM_DASH_FIX, RULE_NAMES, find_style_flags
        from precis.utils.wordcount import PROSE_CHUNK_KINDS

        counts: dict[str, int] = {}
        examples: list[str] = []
        for c in chunks:
            if not c.text or (
                c.chunk_kind not in PROSE_CHUNK_KINDS and c.chunk_kind != "figure"
            ):
                continue
            flags = find_style_flags(c.text)
            for f in flags:
                counts[f.rule] = counts.get(f.rule, 0) + 1
            if flags and c.dc not in examples:
                examples.append(c.dc)
        if not counts:
            return (
                ["✓ house style: no em-dashes, bold/italic markup or `--` in prose."]
                if clear_line
                else []
            )
        per_rule = ", ".join(f"{counts[r]} {r}" for r in RULE_NAMES if r in counts)
        shown = ", ".join(examples[:5])
        tail = f" (+{len(examples) - 5} more)" if len(examples) > 5 else ""
        return [
            f"⚠ house style: {sum(counts.values())} violation(s) in "
            f"{len(examples)} chunk(s) ({per_rule}): {shown}{tail}. "
            f"For an em-dash, {EM_DASH_FIX}. "
            "Remove **bold**/*italic*/_italic_ markup and replace `--`."
        ]

    def _hygiene_sentence_start_lines(
        self, ref_id: int, chunks: list[Any], *, limit: int | None
    ) -> list[str]:
        """Sentence-opener line (gr592934): a sentence in prose or a
        figure caption that opens with a *known* lowercase identifier —
        a lowercase glossary ``term`` short or a built-in
        (:func:`~precis.draft.lint.lowercase_identifiers`) — reads as a
        typo in the export ("autocatpath, the reaction engine, …") and
        house style forbids an italic/bold rescue. The fix: open with
        'The <identifier> …' or set the identifier in `backticks` — both
        exporters render the code span (``\\texttt`` in the PDF, Consolas
        in docx), so the lowercase form stays true. Boundaries are the
        exporter's own (:func:`~precis.export._abbrev.at_sentence_start`),
        so "e.g. precis" mid-sentence never fires. Each distinct
        (``dc``, identifier) opener is one entry — same
        elide-with-a-pointer convention; ``[]`` when clean."""
        from precis.utils.house_style import find_sentence_start_identifiers
        from precis.utils.wordcount import PROSE_CHUNK_KINDS

        ids = _draft_lint.lowercase_identifiers(self.store, ref_id)
        seen: set[tuple[str, str]] = set()
        for c in chunks:
            if not c.text or (
                c.chunk_kind not in PROSE_CHUNK_KINDS and c.chunk_kind != "figure"
            ):
                continue
            flags = find_sentence_start_identifiers(c.text, ids)
            for word in {f.snippet for f in flags}:
                seen.add((c.dc, word))
        if not seen:
            return []
        entries = sorted(f"{dc} ({word!r})" for dc, word in seen)
        shown = ", ".join(entries if limit is None else entries[:limit])
        tail = (
            f" (+{len(entries) - limit} more — see "
            'get {"path": "draft/get", "id": "<slug>", "view": "hygiene"} for the full list)'
            if limit is not None and len(entries) > limit
            else ""
        )
        return [
            f"⚠ {len(entries)} sentence(s) open with a lowercase "
            f"identifier: {shown}{tail}. A lowercase-by-nature name reads "
            "as a typo at line start — open with 'The <identifier> …' or "
            "set it in `backticks` (renders \\texttt in the PDF, Consolas "
            "in docx)."
        ]

    def _hygiene_figure_lines(
        self, chunks: list[Any], *, limit: int | None
    ) -> list[str]:
        """Figure render-health line (gr592765): recipe-carrying figure
        chunks whose image is ``render_pending``, stale (plotted data or
        the recipe changed since the last render — the content-addressed
        ``cached_key`` no longer matches), or recorded-failed
        (``meta.render.failed``, a view figure's version-keyed stamp).
        Without this the pending state was invisible between the put ack
        and the export: a broken recipe surfaced only as a
        ``draft_export`` warning. Read-only — stamps and freshness keys,
        never the sandbox; ``view='render'`` on the draft or on one
        ``dc<id>`` is the check that *executes* the renders. Same
        elide-with-a-pointer convention as the other checks; ``[]`` when
        every figure is rendered and current (or there are none)."""
        from precis.render.figure import needs_render

        bad: list[str] = []
        for c in chunks:
            if c.chunk_kind != "figure":
                continue
            meta = c.meta or {}
            render = meta.get("render")
            if not isinstance(render, dict):
                continue  # an uploaded image — nothing to render
            failed = render.get("failed")
            if isinstance(failed, dict):
                why = f"failed: {failed.get('message') or 'render failed'}"
            elif (meta.get("figure") or {}).get("render_pending"):
                why = "render pending"
            elif needs_render(self.store, c):
                why = "stale — re-renders on next export/view"
            else:
                continue
            bad.append(f"{c.dc} ({why})")
        if not bad:
            return []
        shown = ", ".join(bad if limit is None else bad[:limit])
        tail = (
            f" (+{len(bad) - limit} more — see "
            'get {"path": "draft/get", "id": "<slug>", "view": "hygiene"} for the full list)'
            if limit is not None and len(bad) > limit
            else ""
        )
        return [
            f"⚠ {len(bad)} figure(s) not export-ready: {shown}{tail}. "
            'Run the render check now — get {"path": "draft/get", "id": "<slug>", "view": "render"}'
            " for all, or id='dc<figure>' for one — a "
            "failure otherwise surfaces inside the draft_export job."
        ]

    def _hygiene_caption_lines(
        self, chunks: list[Any], *, limit: int | None
    ) -> list[str]:
        """Caption self-label line (gr592852): figure/table chunks whose
        caption opens with its own "Figure N."/"Table N." label — the
        exporters prepend the assigned number themselves, so the authored
        label prints doubled ("Figure 3: Figure 1b. …"). Catches captions
        already in the draft that the write-path hint
        (:func:`~precis.draft.lint.caption_number_hint`) never saw. Same
        elide-with-a-pointer convention; ``[]`` when no caption carries a
        self-label."""
        bad: list[str] = []
        for c in chunks:
            if c.chunk_kind == "figure":
                cap = c.text or ""
            elif c.chunk_kind == "table":
                cap = _draft_lint.table_caption_text(
                    getattr(c, "meta", None), c.text or ""
                )
            else:
                continue
            if _draft_lint.caption_self_label(cap) is not None:
                bad.append(c.dc)
        if not bad:
            return []
        shown = ", ".join(bad if limit is None else bad[:limit])
        tail = (
            f" (+{len(bad) - limit} more — see "
            'get {"path": "draft/get", "id": "<slug>", "view": "hygiene"} for the full list)'
            if limit is not None and len(bad) > limit
            else ""
        )
        return [
            f"⚠ {len(bad)} figure/table caption(s) carry their own "
            f"Figure/Table number: {shown}{tail}. The export prepends the "
            "assigned 'Figure N:'/'Table N:' itself — drop the authored "
            "label and reference the float from prose with [dc<id>]."
        ]

    def _hygiene_link_origin_lines(self, text: str) -> list[str]:
        """Link-origin line (gr592892): with ``PRECIS_WEB_BASE_URL`` unset
        a dev/collaborator export writes every record-handle link in this
        draft path-only — a PDF viewer cannot open it. Scoped to drafts
        that actually carry a linkable handle (``text`` is the same
        joined body the other checks scan, minus ``code`` chunks): a
        handle-free draft produces no links, so flagging it would only
        train readers past the warning. The fix is one operator-set
        secret per installation, not a draft edit — advisory ``⚠``,
        never a gate; the job event names the same ``precis secret set``
        command. ``[]`` once the origin is configured.

        ``has_record_handles`` runs WITHOUT the store here: the footer
        already scans the whole body on every outline read, and the
        store variant pays a per-paper-token lookup (its dataset
        re-classification) — a cite-heavy draft with no linkable handle
        would cost a query per cite. The one blind spot is a draft whose
        only record handles are dataset papers; the export itself still
        warns unconditionally."""
        from precis.export.audience import (
            has_record_handles,
            link_origin_warnings,
            web_base_url,
        )

        warnings = link_origin_warnings(web_base_url(self.store))
        if not warnings or not has_record_handles(text):
            return []
        return [f"⚠ {w}" for w in warnings]

    def _render_hygiene(
        self, slug: str, ref: Any = None, *, root_handle: str | None = None
    ) -> Response:
        """``get(kind='draft', view='hygiene')`` — gr192827 item 9: the
        complete, un-elided hygiene report (undefined abbreviations +
        whole-paper citations), and nothing else — no outline body, no
        WIP block, no pagination of unrelated content. On a ``dc<heading>``
        handle the report is scoped to that heading's subtree (gr458943)."""
        title = None
        if root_handle is not None:
            root = self.store.drafts.get_draft_chunk(root_handle)
            if root is None:
                raise NotFound(
                    f"draft heading {root_handle} not found",
                    next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists '
                    "live heading handles",
                )
            if root.chunk_kind != "heading":
                raise BadInput(
                    f"hygiene scope must be a heading; {root.dc} is a "
                    f"{root.chunk_kind}",
                    next='get {"path": "draft/get", "id": "<slug>", "view": "hygiene"}',
                )
            chunks = self.store.drafts.reading_order(root.ref_id)
            # gr725421 review: the "AI contributions" line describes the
            # whole manuscript — a section authored anywhere in the draft
            # counts even when this report is scoped to one subtree.
            from precis.export import walker as _export_walker

            draft_ref = self.store.get_ref(kind="draft", id=root.ref_id)
            ai_present = _export_walker.has_ai_contributions(
                chunks, getattr(draft_ref, "title", None)
            )
            scoped: list[Any] = []
            collecting = False
            root_depth = 0
            for c in chunks:
                if c.chunk_id == root.chunk_id:
                    collecting = True
                    root_depth = c.depth
                    scoped.append(c)
                    continue
                if collecting:
                    if c.depth <= root_depth:
                        break
                    scoped.append(c)
            chunks = scoped
            ref_id = root.ref_id
            title = f"under {root.dc}: {root.text}"
        else:
            chunks = self.store.drafts.reading_order(ref.id)
            ref_id = ref.id
            ai_present = None
        lines = self._hygiene_lines(
            ref_id,
            chunks,
            elide=False,
            title=getattr(ref, "title", None),
            ai_contributions_present=ai_present,
        )
        header = (
            f"# {title} — hygiene report"
            if title
            else f"# {ref.title}  ({slug}) — hygiene report"
        )
        if not lines:
            return Response(
                body=f"{header}\n\nclean — no undefined abbreviations or "
                "whole-paper citations found."
            )
        # Drop the leading blank + "## Hygiene" heading _hygiene_lines
        # prepends for the outline footer; this view is already scoped.
        return Response(body="\n".join([header, "", *lines[2:]]))

    def _render_figure_check(self, handle: str) -> Response:
        """``get(kind='draft', id='dc<fig>', view='render')`` — execute this
        figure's render NOW (gr592765), instead of discovering a broken
        recipe inside the whole ``draft_export`` job. Goes straight to
        :func:`precis.render.figure.render_figure_chunk` — not
        ``ensure_rendered`` — so the call re-runs even a fresh or
        known-failed recipe and reports the engine's own verdict: the PNG
        it wrote into ``chunk_blobs``, delivered back to the caller in
        ``Response.images`` (an ``ImageContent`` block on the MCP wire —
        td594437: a byte count reports the render, it does not deliver
        it) and served by the reader's ``/drafts/blob/<dc>`` route, or
        the error tag plus the sandbox child's stderr — the traceback."""
        from precis.render.figure import needs_render, render_figure_chunk

        chunk = self.store.drafts.get_draft_chunk(handle)
        if chunk is None:
            raise NotFound(
                f"draft chunk {handle!r} not found",
                next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists '
                "live chunk handles",
            )
        if chunk.chunk_kind != "figure":
            raise BadInput(
                f"view='render' executes a figure chunk's render recipe; "
                f"{chunk.dc} is a {chunk.chunk_kind}",
                next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists the '
                "draft's figure handles",
            )
        head = f"{chunk.dc} [figure]{'  ⚠ RETIRED' if chunk.retired else ''}"
        meta = chunk.meta or {}
        render = meta.get("render")
        if not isinstance(render, dict):
            blob = self.store.drafts.get_chunk_blob(chunk.dc)
            size = f"{len(blob[0]):,} bytes {blob[1]}" if blob else "no image blob"
            return Response(
                body=(
                    f"{head} — uploaded image, no render recipe ({size}); "
                    "nothing to render. view='render' executes a graph or "
                    "structure-view figure's recipe."
                ),
                images=_blob_image(blob),
            )
        what = "view" if render.get("kind") == "view" else "graph"
        stale = needs_render(self.store, chunk)
        outcome = render_figure_chunk(self.store, chunk.chunk_id)
        if outcome.ok:
            self.store.drafts.clear_render_pending(chunk.chunk_id)
            blob = self.store.drafts.get_chunk_blob(chunk.dc)
            size = f"{len(blob[0]):,} bytes {blob[1]}" if blob else "no blob"
            state = (
                "was render-pending/stale"
                if stale
                else "was already fresh — re-rendered to check"
            )
            key = (outcome.cached_key or "")[:12]
            return Response(
                body=(
                    f"{head} — {what} render ok ({state}): {size} written "
                    f"to chunk_blobs, cached_key {key}…. The PNG travels "
                    "in this result's image block; the reader also serves "
                    f"it at /drafts/blob/{chunk.dc}, exports embed it as-is."
                ),
                images=_blob_image(blob),
            )
        detail = outcome.detail.strip()
        fix = (
            f"{render_verb('edit', 'draft', id=str(chunk.dc), render='…', plots=['dc<id>'])}"
            if what == "graph"
            else f"{render_verb('edit', 'draft', id=str(chunk.dc), view={'source': 'structure:<slug>'})}"
        )
        return Response(
            body=(
                f"{head} — {what} render failed ({outcome.error})"
                + (f":\n\n{detail}" if detail else "")
                + f"\n\nThe figure stays render-pending — draft_export "
                "surfaces this same failure. next: fix the recipe — "
                f"{fix}; this view re-runs it."
            )
        )

    def _render_figures_check(self, ref: Any) -> Response:
        """``get(kind='draft', id='<slug>', view='render')`` — the pre-export
        figure render check (gr592765): every live figure chunk through
        :func:`precis.render.figure.ensure_rendered`, the exact lazy pass
        the exporters and the reader's blob route run, so the verdict per
        figure — rendered now / already fresh / failed / uploaded image —
        surfaces here instead of inside a ``draft_export`` job's warnings.
        A figure known-failed at its current inputs reports the stamped
        failure without re-paying the render (matching what export would
        do); the ``dc<id>``-level ``view='render'`` re-executes it."""
        from precis.render.figure import ensure_rendered, needs_render

        figures = [
            c
            for c in self.store.drafts.reading_order(ref.id)
            if c.chunk_kind == "figure"
        ]
        label = ref.slug or ref.id
        head = f"# {ref.title}  ({label}) — figure render check"
        if not figures:
            return Response(body=f"{head}\n\nno figure chunks.")
        lines: list[str] = []
        n_run = n_fresh = n_image = n_fail = 0
        for c in figures:
            meta = c.meta or {}
            if not isinstance(meta.get("render"), dict):
                n_image += 1
                lines.append(f"{c.dc}  skipped — uploaded image, no render recipe")
                continue
            stale = needs_render(self.store, c)
            err = ensure_rendered(self.store, c)
            if err:
                n_fail += 1
                lines.append(f"{c.dc}  FAILED — {err}")
            elif stale:
                n_run += 1
                lines.append(f"{c.dc}  rendered now")
            else:
                n_fresh += 1
                lines.append(f"{c.dc}  fresh — image already current")
        rows = "\n".join(lines)
        body = (
            f"{head}\n\n{rows}\n\n"
            f"{n_run} rendered now, {n_fresh} fresh, "
            f"{n_image} uploaded image(s), {n_fail} failed."
        )
        if n_fail:
            body += (
                "\n→ per-figure traceback + a forced re-run: "
                'get {"path": "draft/get", "id": "dc<id>", "view": "render"}. Fix the '
                'recipe with create {"path": "draft/edit", "id": "dc<id>", "render": "…", "plots": ["dc<id>"]}'
                " or "
                "args={'view': {'source': 'structure:<slug>', …}}."
            )
        return Response(body=body, result_count=len(figures))

    def _cited_paper_ref_ids(self, chunks: list[Any]) -> list[int]:
        """Every paper/patent cite token in the draft
        (:func:`~precis.draft.lint.find_paper_cite_tokens`, one
        pass per chunk), resolved to its target ``ref_id``, in mention
        order with repeats kept (a paper cited twice appears twice).
        Shared by :meth:`_taproot_hub_scoreboard` (which counts cited
        *passages*, so needs the repeats) and :meth:`_hygiene_doi_line`
        (which counts distinct cited *papers*, via ``set()`` over this
        same list) — one chunk scan feeds both instead of each mining the
        draft separately."""
        from precis.utils.mentions import resolve_handle_target

        out: list[int] = []
        for c in chunks:
            if not c.text:
                continue
            for tok in _draft_lint.find_paper_cite_tokens(c.text):
                target = resolve_handle_target(self.store, tok)
                if target is not None:
                    out.append(target.dst_ref_id)
        return out

    def _hygiene_dead_pin_lines(
        self, chunks: list[Any], *, limit: int | None
    ) -> list[str]:
        """gr690836 item 5: chunk-handle pins/cites that a merge's id
        re-mint killed or redirected.

        Every ``[fi<id>>pc<id>]`` pin handle and every bare ``[pc<id>]``
        cite in the draft resolves once through
        :meth:`Store.resolve_handle`: a miss is a *dead* pin (the chunk
        row is gone and no ``chunk_supersede`` row covers it — nothing
        else in the surface says so); a ``redirected_from`` hit is a
        *moved* pin whose text still works but names the pre-merge id —
        re-pin the new handle so the cite survives any later repair that
        retires the map entry's readability. Resolve failures are
        advisory-only (a DB blip must never block a draft read).
        """
        from precis.nanopub import pin_lint
        from precis.utils import mentions

        dead: list[str] = []
        moved: list[str] = []
        seen: set[str] = set()
        for c in chunks:
            if not c.text or c.chunk_kind == "code":
                continue
            handles = [h for pin in pin_lint.find_pins(c.text) for h in pin.handles]
            handles.extend(
                m.group("bare")
                for m in mentions.BARE_BRACKET_REF_PATTERN.finditer(c.text)
            )
            for handle in handles:
                if handle in seen:
                    continue
                seen.add(handle)
                parsed = handle_registry.parse(handle)
                if parsed is None or not parsed[1]:
                    continue
                try:
                    resolved = self.store.resolve_handle(handle)
                except Exception:
                    continue
                if resolved is None:
                    dead.append(f"{c.dc}:{handle}")
                elif resolved.redirected_from is not None:
                    new_h = (
                        handle_registry.try_format(
                            resolved.kind, resolved.chunk_id, chunk=True
                        )
                        if resolved.chunk_id is not None
                        else None
                    )
                    moved.append(f"{c.dc}:{handle} → {new_h or resolved.public_id}")
        out: list[str] = []
        if dead:
            shown = ", ".join(dead if limit is None else dead[:limit])
            tail = (
                f" (+{len(dead) - limit} more — see "
                'get {"path": "draft/get", "id": "<slug>", "view": "hygiene"} for the full list)'
                if limit is not None and len(dead) > limit
                else ""
            )
            out.append(
                f"⚠ {len(dead)} dead chunk pin(s): {shown}{tail}. The "
                "pinned passage is gone (its paper merged with no "
                "same-text survivor) — re-ground the sentence: "
                'search {"t": "paper", "q": "<q>"} for the passage and re-pin '
                "its pc<id>."
            )
        if moved:
            shown = ", ".join(moved if limit is None else moved[:limit])
            tail = (
                f" (+{len(moved) - limit} more — see "
                'get {"path": "draft/get", "id": "<slug>", "view": "hygiene"} for the full list)'
                if limit is not None and len(moved) > limit
                else ""
            )
            out.append(
                f"⚠ {len(moved)} merged chunk pin(s): {shown}{tail}. The "
                "old pc<id> still resolves via chunk_supersede — re-pin "
                "the new handle so the cite reads what you meant."
            )
        return out

    def _hygiene_hub_posture_lines(
        self, ref_id: int, *, limit: int | None
    ) -> list[str]:
        """gr263023: the default finding-search result deliberately keeps
        a refuted/disputed/drifted claim hub visible rather than
        filtering it out (:func:`~precis.handlers.finding.is_refuted` —
        every judged edge came back negative), so a citing draft is the
        one place the signal must reach without a second lookup. Reads
        this draft's outbound ``cites`` targets
        (:func:`~precis.nanopub.overview.draft_cited_hub_ids`) and their
        posture (:func:`~precis.nanopub.overview.hub_rows`, ref-scoped —
        no new SQL), then lists exactly the ones that hit ``refuted``,
        ``disputed`` (a live ``contradicts`` edge), or ``drifted``
        (reworded out from under its frozen string). Same elide-with-a-
        pointer convention as the other checks in :meth:`_hygiene_lines`;
        ``[]`` when the draft cites no hub, or every cited hub is clean."""
        from precis.handlers.finding import is_refuted
        from precis.nanopub.overview import draft_cited_hub_ids, hub_rows

        cited = draft_cited_hub_ids(self.store, ref_id)
        if not cited:
            return []
        rows = hub_rows(self.store, ref_ids=sorted(cited))
        entries: list[str] = []
        for row in rows:
            conds = [
                name
                for name, on in (
                    ("disputed", row.disputed),
                    ("drifted", row.drifted),
                    ("refuted", is_refuted(row)),
                )
                if on
            ]
            if conds:
                entries.append(f"fi{row.ref_id} ({', '.join(conds)})")
        if not entries:
            return []
        shown = ", ".join(entries if limit is None else entries[:limit])
        tail = (
            f" (+{len(entries) - limit} more — see "
            'get {"path": "draft/get", "id": "<slug>", "view": "hygiene"} for the full list)'
            if limit is not None and len(entries) > limit
            else ""
        )
        return [
            f"⚠ {len(entries)} cited claim hub(s) with a bad posture: {shown}{tail}."
        ]

    def _hygiene_drift_lines(self, ref_id: int, *, limit: int | None) -> list[str]:
        """The fourth hygiene check (docs/backlog/cite-pins-hub-version.md):
        ``cites`` edges whose pinned hub version has moved on since the
        citing prose was written — :func:`~precis.draft.lint.
        find_drifted_cites`. One ``⚠`` line per drifted cite, each naming
        the citing ``dc<id>`` and quoting both statements — ``was "<old>",
        now "<new>"`` — so a reader doesn't need a second pass to see what
        changed. An edge stamped before the title pin existed carries a
        pub_id but no title (:attr:`~precis.draft.lint.
        DriftedCite.stamped_title` is ``None``): that degrades to "old
        statement not recorded", never a crash and never a claimed-empty
        old title.

        Same elide-with-a-pointer convention as the other checks in
        :meth:`_hygiene_lines`: ``limit`` truncates the *rendered* line
        count to 8 for the outline footer, with a trailing ``ℹ`` pointer to
        ``view='hygiene'`` for the rest; ``None`` (the hygiene view) prints
        every drifted cite.

        The unstamped count (cites to a hub predating version pinning) is
        NOT drift — it's unknown, not stale — so it renders as its own
        ``ℹ`` line, never folded into the drifted list or counted against
        it. ``[]`` when the draft has no drifted or unstamped cites."""
        drifted, unstamped = _draft_lint.find_drifted_cites(self.store, ref_id)
        out: list[str] = []
        if drifted:
            shown = drifted if limit is None else drifted[:limit]
            for d in shown:
                old = (
                    f'"{d.stamped_title}"'
                    if d.stamped_title is not None
                    else "old statement not recorded"
                )
                out.append(
                    f'⚠ drifted cite at {d.dc}: was {old}, now "{d.current_title}" '
                    f"(fi{d.hub_ref_id} was reworded since this passage was "
                    "written against it)."
                )
            if limit is not None and len(drifted) > limit:
                out.append(
                    f"ℹ +{len(drifted) - limit} more drifted cite(s) — see "
                    'get {"path": "draft/get", "id": "<slug>", "view": "hygiene"} for the full list.'
                )
        if unstamped:
            out.append(
                f"ℹ {unstamped} cite(s) to a claim hub predate version pinning "
                "(stamped before this check existed) — drift status unknown."
            )
        return out

    def _hygiene_condition_lines(self, ref_id: int, *, limit: int | None) -> list[str]:
        """Warn-only: bullets citing a claim hub whose title omits must-state
        conditions (:func:`~precis.draft.lint.find_condition_gap_cites`,
        me691778). One summary line
        (hubs and bullets per family), then one ``⚠ conditions:`` line per
        bullet; ``limit`` caps the per-bullet lines with a ``view='hygiene'``
        pointer, ``None`` lists all. ``[]`` when nothing is flagged."""
        cites = _draft_lint.find_condition_gap_cites(self.store, ref_id)
        if not cites:
            return []
        fam_hubs: dict[str, set[int]] = {}
        fam_bullets: dict[str, set[int]] = {}
        for c in cites:
            fam = c.gaps[0].family
            fam_hubs.setdefault(fam, set()).add(c.hub_ref_id)
            fam_bullets.setdefault(fam, set()).add(c.chunk_id)
        per_family = ", ".join(
            f"{fam}: {len(fam_hubs[fam])} hub(s)/{len(fam_bullets[fam])} bullet(s)"
            for fam in sorted(fam_hubs)
        )
        all_hubs = {c.hub_ref_id for c in cites}
        all_bullets = {c.chunk_id for c in cites}
        out = [
            f"⚠ conditions: {len(all_bullets)} bullet(s) cite {len(all_hubs)} "
            f"claim hub(s) whose statement omits must-state conditions "
            f"({per_family}). Fix: precis taproot conditions-sweep "
            f"--draft {ref_id}; read the paper's Methods for the values."
        ]
        shown = cites if limit is None else cites[:limit]
        for c in shown:
            g = c.gaps[0]
            out.append(
                f"⚠ conditions: {c.dc} cites fi{c.hub_ref_id} ({g.family}): "
                f"no {', '.join(g.missing)} — {g.hint}"
            )
        if limit is not None and len(cites) > limit:
            out.append(
                f'ℹ (+{len(cites) - limit} more — see get {{"path": "draft/get", "id": "<slug>", "view": "hygiene"}}'
                " for the full list)."
            )
        return out

    def _taproot_hub_scoreboard(self, cited_ref_ids: list[int]) -> tuple[int, int]:
        """``(grounded, total)`` over ``cited_ref_ids``
        (:meth:`_cited_paper_ref_ids` — one entry per cited *passage*,
        repeats included). ``grounded`` is the subset whose paper already
        has ≥1 Taproot claim hub (:func:`~precis.taproot.lookup.
        hubs_grounded_by_paper`) available to cite instead. Caches the
        per-paper hub check so a paper cited from many passages costs one
        lookup, not N."""
        from precis.taproot.lookup import hubs_grounded_by_paper

        hub_cache: dict[int, bool] = {}
        grounded = 0
        for rid in cited_ref_ids:
            has_hub = hub_cache.get(rid)
            if has_hub is None:
                has_hub = bool(hubs_grounded_by_paper(self.store, rid))
                hub_cache[rid] = has_hub
            if has_hub:
                grounded += 1
        return grounded, len(cited_ref_ids)

    def _hygiene_doi_line(
        self,
        ref_ids: list[int],
        identifiers: dict[int, dict[str, str]],
        refs_by_id: dict[int, Any],
    ) -> str:
        """One line: DOI completeness + validity over every *distinct*
        cited paper in the draft (gr690484) — advisory only, never affects
        export. ``ref_ids`` is the deduped cite mine (one token scan in
        :meth:`_hygiene_lines` feeds this, the taproot scoreboard and the
        author-source line; ``identifiers``/``refs_by_id`` are that same
        caller's batched lookups). Uses the shared
        :func:`~precis.export.retraction.summarize_doi_completeness`
        classifier, so the wording can't drift from the citations-lifecycle
        view's own DOI line. Empty string when the draft cites no papers."""
        from precis.export.retraction import summarize_doi_completeness

        if not ref_ids:
            return ""
        line = summarize_doi_completeness(ref_ids, identifiers, refs_by_id)
        marker = "ℹ" if line.startswith("all ") else "⚠"
        return f"{marker} DOI: {line}."

    @staticmethod
    def _hygiene_author_source_stale(ref: Any, doi: str | None) -> bool:
        """True when :meth:`_hygiene_author_source_line` would flag this
        ref: a DOI on file (the enrich pass can repair the byline from
        it), paper kind, not human-verified, and the byline not already
        Crossref-sourced. The record-completeness line defers its author
        leg only for refs this predicate passes — otherwise a DOI-bearing
        record exempt from the source line (human-verified or
        Crossref-stamped) with an empty byline carries no author warning
        at all (review td732177)."""
        if not doi:
            return False
        if ref is None or getattr(ref, "kind", None) != "paper":
            return False
        if getattr(ref, "human_verified_at", None) is not None:
            return False
        return ((getattr(ref, "meta", None) or {}).get("authors_source")) != "crossref"

    def _hygiene_author_source_line(
        self,
        ref_ids: list[int],
        identifiers: dict[int, dict[str, str]],
        refs_by_id: dict[int, Any],
        *,
        limit: int | None,
    ) -> str:
        """One advisory line: cited papers that carry a DOI but whose
        byline never came from Crossref (``meta.authors_source`` ≠
        ``'crossref'`` — S2 prefill, the comma-split heuristic, or a raw
        ingest wrote it, or it's still empty). Crossref is the canonical
        author source (:mod:`precis.ingest.paper_meta_enrich`), so with a
        DOI on file these bylines are repairable and, until repaired,
        the likely cause of a bibliography's mixed initials/spacing —
        the enrich pass drains its backlog newest-first, so an old
        paper's turn effectively never comes without a nudge like this.
        ``human_verified_at`` refs are exempt (a hand correction
        outranks Crossref; enrich itself skips them too), as are
        non-``paper`` kinds (patents don't go through Crossref).
        Same shared batched lookups and elide-with-a-pointer convention
        as :meth:`_hygiene_doi_line`. Empty string when nothing is stale.
        """
        stale: list[str] = []
        for rid in ref_ids:
            ref = refs_by_id.get(rid)
            if not self._hygiene_author_source_stale(
                ref, (identifiers.get(rid) or {}).get("doi")
            ):
                continue
            stale.append(getattr(ref, "slug", None) or f"pa{rid}")
        if not stale:
            return ""
        shown = ", ".join(stale if limit is None else stale[:limit])
        tail = (
            f" (+{len(stale) - limit} more — see "
            'get {"path": "draft/get", "id": "<slug>", "view": "hygiene"} for the full list)'
            if limit is not None and len(stale) > limit
            else ""
        )
        return (
            f"⚠ {len(stale)} cited paper(s) have a DOI but authors not yet "
            f"Crossref-resolved: {shown}{tail}. Bylines may be inconsistent "
            "(jammed/missing initials); the paper-meta enrich pass repairs "
            "them from the DOI — no draft edit needed."
        )

    def _hygiene_record_completeness_line(
        self,
        ref_ids: list[int],
        identifiers: dict[int, dict[str, str]],
        refs_by_id: dict[int, Any],
        *,
        limit: int | None,
    ) -> str:
        """One advisory line: cited papers whose record cannot print a
        full reference — no authors, no year, or no venue (gr725252).
        The author-source line above owns the DOI-bearing byline case
        (repairable by the enrich pass) only where it reports the ref
        (the shared :meth:`_hygiene_author_source_stale` predicate): a
        human-verified or Crossref-stamped record with an empty byline
        is not repairable that way, so it counts here — pa714353 (Haddon
        1993, title only, no DOI) slipped past every check and printed as
        a bare title. Typed whole-record cites (software/dataset, gr514384)
        and legacy DataCite records typed only by entry_type are exempt
        from the venue leg: they have no venue by design. This check
        deliberately omits volume, pages and article number because
        those locators vary by publication format.
        Same shared batched lookups and elide-with-a-pointer convention
        as :meth:`_hygiene_doi_line`. Empty string when every cited
        record is complete."""
        incomplete: list[str] = []
        for rid in ref_ids:
            ref = refs_by_id.get(rid)
            if ref is None or getattr(ref, "kind", None) != "paper":
                continue
            missing: list[str] = []
            author_deferred = self._hygiene_author_source_stale(
                ref, (identifiers.get(rid) or {}).get("doi")
            )
            if not getattr(ref, "authors", None) and not author_deferred:
                missing.append("authors")
            if getattr(ref, "year", None) is None:
                missing.append("year")
            meta = getattr(ref, "meta", None) or {}
            whole_record = record_type_of(meta) or meta.get("entry_type") in (
                "software",
                "dataset",
            )
            if not whole_record and not (
                meta.get("journal") or meta.get("venue") or meta.get("container_title")
            ):
                missing.append("venue")
            if missing:
                slug = getattr(ref, "slug", None) or f"pa{rid}"
                incomplete.append(f"{slug} (no {'/'.join(missing)})")
        if not incomplete:
            return ""
        shown = ", ".join(incomplete if limit is None else incomplete[:limit])
        tail = (
            f" (+{len(incomplete) - limit} more — see "
            'get {"path": "draft/get", "id": "<slug>", "view": "hygiene"} for the full list)'
            if limit is not None and len(incomplete) > limit
            else ""
        )
        return (
            f"⚠ {len(incomplete)} cited paper(s) lack author/year/venue on "
            f"their record: {shown}{tail}. Repair with "
            'create {"path": "paper/edit", "id": "<slug>", "authors": ["<author>"], '
            '"year": "<year>", "journal": "<journal>", "booktitle": "<booktitle>", '
            '"publisher": "<publisher>"}.'
        )

    def _hygiene_mononym_line(
        self,
        ref_ids: list[int],
        refs_by_id: dict[int, Any],
        *,
        limit: int | None,
    ) -> str:
        """One advisory line: cited papers whose byline holds a one-word
        author name (gr732612). A reference list must follow the printed
        article, so a single-token name usually means the surname was
        lost — the pre-fix ORCID cross-check pasted a one-word profile
        name over the byline (pa714283's "Jedeok"), and a lookup tier or
        hand edit can store one too — though a genuinely mononymic
        byline is possible, so this warns for a human check rather than
        repairing. This cite-time line is the only signal — a per-paper
        alert raised by the cross-check was removed for having no
        resolution path once the byline was corrected (and for firing on
        genuine mononyms), so a record damaged before the orcid_enrich
        fix — or a mononym written by a non-ORCID writer — surfaces here.
        Names each flagged author. Non-``paper`` kinds are
        out of scope (patent inventor fields differ). Same shared
        batched lookups and elide-with-a-pointer convention as
        :meth:`_hygiene_doi_line`. Empty string when every cited byline
        is multi-word."""
        flagged: list[str] = []
        for rid in ref_ids:
            ref = refs_by_id.get(rid)
            if ref is None or getattr(ref, "kind", None) != "paper":
                continue
            mononyms = [
                n
                for n in author_names(getattr(ref, "authors", None))
                if len(n.split()) == 1
            ]
            if mononyms:
                slug = getattr(ref, "slug", None) or f"pa{rid}"
                flagged.append(f"{slug} ({', '.join(mononyms)})")
        if not flagged:
            return ""
        shown = ", ".join(flagged if limit is None else flagged[:limit])
        tail = (
            f" (+{len(flagged) - limit} more — see "
            'get {"path": "draft/get", "id": "<slug>", "view": "hygiene"} for the full list)'
            if limit is not None and len(flagged) > limit
            else ""
        )
        return (
            f"⚠ {len(flagged)} cited paper(s) have a one-word author name: "
            f"{shown}{tail}. A byline must follow the printed article — a "
            "lost surname (e.g. a mononymic ORCID profile written over the "
            'printed name, gr732612) prints as "…; Jedeok; …" in the '
            "bibliography. Check the record against the article and repair "
            'with create {"path": "paper/edit", "id": "<slug>", "authors": []}.'
        )

    def _work_lines(self, ref_id: int) -> list[str]:
        """Surface stuck / in-flight work on this draft (Fix A): the open
        todos in the draft's project subtree that are blocked by a
        failure bubble or have a live/failed child job. Without this a
        failed enrichment job parks the parent silently and never
        registers when you look at the draft itself."""
        try:
            items = self.store.drafts.draft_attached_work(ref_id)
        except Exception:
            log.warning(
                "draft: attached-work walk failed for %s", ref_id, exc_info=True
            )
            return []
        if not items:
            return []
        out = ["", "## Work in progress"]
        for it in items:
            mark = "⚠ blocked" if it.blocked else "⚙ in flight"
            jobs = _summarize_job_counts(it.jobs)
            suffix = f" — {jobs}" if jobs else ""
            out.append(f"{mark}  todo:{it.todo_id}  {it.title}{suffix}")
        out.append(
            '\nNext: get {"path": "todo/get", "id": "<id>"} to inspect; a blocked todo '
            "carries a child-failed:<job> bubble — retry, split, or drop it "
            "(tag remove the bubble + STATUS:done) to unblock the parent."
        )
        return out

    def _cite_gap_lines(self, ref: Any) -> list[str]:
        """The cite_gap pass's one-line note (gr690331 §3): restamped on
        ``meta.cite_gap`` after each classification run when new
        classifier-relevant papers appeared — surfaced in the outline so
        the draft sees it on its next open, no events."""
        sub = (getattr(ref, "meta", None) or {}).get("cite_gap")
        note = sub.get("note") if isinstance(sub, dict) else None
        if not isinstance(note, str) or not note.strip():
            return []
        return ["", f"## Cite-gap\n{note.strip()}"]

    def _render_history(self, handle: str, args: dict[str, Any] | None) -> Response:
        """``view='history'`` — one chunk's ``chunk_events``, newest first.

        The read that replaced digging pre-edit text out of
        ``chunk_events`` by SQL. ``args={'page_size': N}`` raises the
        default 50-row cap, up to 500 (``limit`` the deprecated alias,
        gr514469)."""
        _off, size, readings = slice_window(
            args, where='get {"path": "draft/get", "view": "history"}', coerce=True
        )
        if (args or {}).get("page") is not None or (args or {}).get(
            "offset"
        ) is not None:
            raise BadInput(
                "view='history' is a newest-N window — 'page'/'offset' don't apply",
                next=f"{render_verb('get', 'draft', id=str(handle), view='history', page_size=100)}",
            )
        limit = 50 if size is None else size
        if not 1 <= limit <= 500:
            raise BadInput(
                f"history page_size must be an int in 1..500, got {limit!r}",
                next=f"{render_verb('get', 'draft', id=str(handle), view='history', page_size=100)}",
            )
        chunk = self.store.drafts.get_draft_chunk(handle)
        if chunk is None:
            raise NotFound(
                f"draft chunk {handle!r} not found",
                next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists live '
                "chunk handles",
            )
        events = self.store.drafts.chunk_events(chunk.chunk_id, limit=limit)
        header = f"# {chunk.dc} — history (newest first)"
        if not events:
            return interpreted(
                Response(body=f"{header}\n\nno chunk_events recorded for {chunk.dc}"),
                readings,
            )
        rows = []
        for e in events:
            prev = (e["prev_text"] or "").strip()
            first = prev.splitlines()[0] if prev else ""
            source = e["source"]
            rows.append(
                {
                    "ts": e["ts"].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "event": e["event_kind"],
                    "source": ",".join(f"{k}={v}" for k, v in sorted(source.items())),
                    "sha": (e["content_sha"] or "")[:12],
                    "prev": first[:120] + "…" if len(first) > 120 else first,
                }
            )
        table = render_agent_table(
            rows, schema=["ts", "event", "source", "sha", "prev"]
        )
        more = (
            f'\n\nshowing the newest {limit}; "page_size": "<N>" (≤500) for more'
            if len(events) == limit
            else ""
        )
        return interpreted(Response(body=f"{header}\n\n{table}{more}"), readings)

    def _render_proposals(self, handle: str) -> Response:
        """``view='proposals'`` — open anchored todos carrying
        ``meta.proposed_text``, each as a unified diff against the
        chunk's current text. Read-only: accepting one is an ordinary
        ``edit`` by the reviewer."""
        chunk = self.store.drafts.get_draft_chunk(handle)
        if chunk is None:
            raise NotFound(
                f"draft chunk {handle!r} not found",
                next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists live '
                "chunk handles",
            )
        props = self.store.drafts.open_proposals(chunk.chunk_id)
        header = f"# {chunk.dc} — proposals  sha:{content_sha(chunk.text)[:12]}"
        if not props:
            return Response(
                body=(
                    f"{header}\n\nno open proposals. File one: "
                    f"{
                        render_verb(
                            'put',
                            'todo',
                            text='<why>',
                            meta={'anchor': chunk.dc, 'proposed_text': '<replacement>'},
                        )
                    }"
                )
            )
        blocks = []
        for p in props:
            diff = format_unified_diff(
                chunk.text or "", p["proposed_text"], file_label=chunk.dc
            )
            blocks.append(
                f"## td{p['ref_id']} — {p['title']}\n"
                f"{diff or '(identical to the current text)'}"
            )
        return Response(
            body=f"{header}\n\n"
            + "\n\n".join(blocks)
            + f"\n\nAccept: {render_verb('edit', 'draft', id=str(chunk.dc), text='<proposed>', base_sha='<sha above>')}"
            f", then close "
            'the todo with create {"path": "todo/tag", "id": "td<N>", "add": ["STATUS:done"]}.'
        )

    def _render_table_select(self, dc: str, sel: str, raw: str) -> Response:
        """``dc<N>~<sel>`` — read inside a table chunk by stable ids
        (spreadsheet-tables 1a): ``<rowid>.<colid>`` one cell, ``<id>``
        one row or column, ``<id>..<id>`` a row/column range in current
        order. A cell's column may also be named; resolve it to its stable
        id before rendering so both spellings return the same address.
        A deleted id reports as dangling."""
        from precis.utils import handle_registry as _hr
        from precis.utils.table_data import cell_text

        nxt = (
            f"{render_verb('get', 'draft', id=dc)} lists the table's row/col ids "
            "on the 'ids:' line under the grid"
        )
        chunk = self.store.drafts.get_draft_chunk(dc)
        if chunk is None or chunk.retired:
            raise NotFound(f"draft chunk {dc!r} not found", next=nxt)
        if chunk.chunk_kind != "table":
            raise BadInput(
                f"~{sel} selects inside a table chunk — {dc} is {chunk.chunk_kind!r}",
                next=nxt,
            )
        tbl = (chunk.meta or {}).get("table") or {}
        columns = tbl.get("columns") or []
        rowmeta = tbl.get("rowmeta") or []
        if not columns:
            raise BadInput(
                f"{dc} has no stable row/column ids (a pre-schema table "
                "or a recovered LaTeX grid)",
                next=f"{render_verb('get', 'draft', id=dc)} for the plain read. "
                "A structured edit can mint IDs. Setting caption= replaces "
                "the caption and converts recovered LaTeX to Markdown, "
                "dropping layout such as multicolumn spans.",
            )
        # Same ``ids:`` trailer the plain chunk read appends — the full
        # pool, so a row/cell select still shows the column ids a
        # follow-up ``cell=`` needs.
        _ids = table_ids_line(tbl)
        ids_tail = f"\n{_ids}" if _ids else ""
        if "." in sel and ".." not in sel:
            row_ref, col_ref = sel.split(".", 1)
            # IDs win over names, matching every table edit resolver.
            col = next((c for c in columns if c.get("id") == col_ref), None)
            if col is None:
                col = next((c for c in columns if c.get("name") == col_ref), None)
            if col is not None:
                sel = f"{row_ref}.{col['id']}"
        if not re.fullmatch(_hr.TABLE_SEL_PATTERN, sel):
            raise BadInput(
                f"~{sel!r} is not a table selector — <rowid>.<colid>, "
                "<id> or <id>..<id>",
                next=nxt,
            )
        rows = tbl.get("rows") or []
        if ".." in sel:
            a, b = sel.split("..", 1)
            for pool, label in ((rowmeta, "row"), (columns, "column")):
                ia = next((i for i, e in enumerate(pool) if e.get("id") == a), None)
                ib = next((i for i, e in enumerate(pool) if e.get("id") == b), None)
                if ia is not None and ib is not None:
                    if ia > ib:
                        ia, ib = ib, ia
                    body = (
                        table_toon(tbl, rows=sel)
                        if label == "row"
                        else table_toon(tbl, cols=sel, rows=[])
                    )
                    return Response(body=f"{dc}~{sel}\n{body}" + ids_tail)
            raise NotFound(
                f"~{sel!r} endpoints must both be {label} ids in {dc} "
                "(or the id is dangling — deleted ids never reappear)",
                next=nxt,
            )
        if "." in sel:
            row_id, col_id = sel.split(".", 1)
            ri = next(
                (i for i, rm in enumerate(rowmeta) if rm.get("id") == row_id),
                None,
            )
            ci = next(
                (i for i, c in enumerate(columns) if c.get("id") == col_id),
                None,
            )
            if ri is None or ci is None:
                raise NotFound(
                    f"dangling cell id in {dc}~{sel} "
                    f"({'row' if ri is None else 'column'} side)",
                    next=nxt,
                )
            return Response(body=f"{dc}~{sel}\n{cell_text(rows[ri][ci])}" + ids_tail)
        ri = next((i for i, rm in enumerate(rowmeta) if rm.get("id") == sel), None)
        if ri is not None:
            names = [c["name"] for c in columns]
            vals = [cell_text(c) for c in rows[ri]]
            return Response(
                body=f"{dc}~{sel}\n"
                + ", ".join(f"{n}={v}" for n, v in zip(names, vals))
                + ids_tail
            )
        ci = next((i for i, c in enumerate(columns) if c.get("id") == sel), None)
        if ci is not None:
            col = columns[ci]
            return Response(
                body=f"{dc}~{sel}  ({col['name']})\n"
                + table_toon(tbl, cols=[sel])
                + ids_tail
            )
        raise NotFound(
            f"dangling id {sel!r} in {dc} — no such row or column "
            "(deleted ids never reappear)",
            next=nxt,
        )

    def _render_table_toon(
        self, handle: str, view: str, args: dict[str, Any] | None
    ) -> Response:
        """``view='toon'`` / ``view='table'`` on a table chunk
        (spreadsheet-tables 1b): the id-addressed TOON grid —
        ``{#}`` row-id column, ``<id>:<name> [unit] <from> =formula``
        header cells — or the same selection as GFM. Filters ride
        ``args={'cols','rows','where'}``; ``view='table'`` also takes
        ``offset``/``limit`` over the selected rows, and a page that
        doesn't fit the result budget shrinks to whole rows with a
        ``next:`` continuation (gr794781). Every read ends in the
        ``hash:`` line can guard a whole-grid replacement. Patches also
        need stored row IDs."""
        a = dict(args or {})
        chunk = self.store.drafts.get_draft_chunk(handle)
        if chunk is None or chunk.retired:
            raise NotFound(
                f"draft chunk {handle!r} not found",
                next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists '
                "live chunk handles",
            )
        if chunk.chunk_kind != "table":
            raise BadInput(
                f"view={view!r} applies to a chunk_kind='table' chunk — "
                f"{chunk.dc} is {chunk.chunk_kind!r}",
                next=f"{render_verb('get', 'draft', id=chunk.dc)} for the plain read",
            )
        meta = chunk.meta or {}
        tbl = meta.get("table") or {}
        if not tbl.get("columns"):
            raise BadInput(
                f"{chunk.dc} has no stable row/column ids (a pre-schema "
                "table or a recovered LaTeX grid)",
                next=f"{render_verb('get', 'draft', id=chunk.dc)} for the plain read. "
                "Setting caption= replaces the caption and converts recovered "
                "LaTeX to Markdown, dropping layout such as multicolumn spans.",
            )
        cols, rows, where = a.get("cols"), a.get("rows"), a.get("where")
        h = table_content_hash(tbl)
        if view == "table":
            return self._render_table_page(chunk.dc, tbl, meta.get("caption"), h, a)
        body = (
            f"{chunk.dc}\n"
            + table_toon(tbl, cols=cols, rows=rows, where=where)
            + f"\nhash: {h}"
        )
        return Response(body=body)

    @staticmethod
    def _render_table_page(
        dc: str, tbl: dict[str, Any], caption: str | None, h: str, args: dict[str, Any]
    ) -> Response:
        from precis.utils.table_toon import (
            _resolve_col_list,
            _resolve_row_list,
            compile_where,
        )

        offset, limit = args.get("offset", 0), args.get("limit")
        if (
            type(offset) is not int
            or offset < 0
            or ("limit" in args and (type(limit) is not int or limit < 1))
        ):
            raise BadInput(
                "table offset must be a nonnegative integer and limit a positive integer",
                next=f"{render_verb('get', 'draft', id=dc, view='table', offset=0, limit=10)}",
            )
        columns = tbl["columns"]
        rowmeta = tbl.get("rowmeta") or []
        data = tbl.get("rows") or []
        ci = _resolve_col_list(columns, args.get("cols"))
        ri = _resolve_row_list(rowmeta, args.get("rows"))
        if (where := args.get("where")) is not None:
            pred = compile_where(str(where), columns)
            ri = [i for i in ri if i < len(data) and pred(data[i])]
        selected_cols = [columns[j] for j in ci]
        header = [col["name"] for col in selected_cols]
        page = ri[offset:] if limit is None else ri[offset : offset + limit]
        selection: dict[str, Any] = {
            k: args[k] for k in ("cols", "rows", "where", "limit") if k in args
        }

        def render(count: int) -> str:
            indices = page[:count]
            md = table_to_markdown(
                {"header": header, "rows": [[data[i][j] for j in ci] for i in indices]},
                caption=caption,
                escape_backslashes=False,
            )
            ids = table_ids_line(
                {"rowmeta": [rowmeta[i] for i in indices], "columns": selected_cols}
            )
            end = offset + count
            continuation = ""
            if end < len(ri):
                next_args = {**selection, "offset": end}
                continuation = (
                    f"\n… showing rows {offset + 1}–{end} of {len(ri)} selected rows"
                    f"\nnext: {render_verb('get', 'draft', id=dc, view='table', args=next_args)}"
                )
            ids_line = f"\n{ids}" if ids else ""
            return f"{dc}\n{md}{ids_line}{continuation}\nhash: {h}"

        body = render(len(page))

        def fit(cap: int) -> str:
            candidate = body
            count = len(page)
            while body_bytes(candidate) > cap:
                if count <= 1:
                    raise ResultBudgetExceeded(
                        f"draft table {dc} cannot fit this page under the {cap}-byte budget",
                        next="select fewer columns with cols= at the same offset; "
                        + _table_read_hint(dc),
                    )
                count //= 2
                candidate = render(count)
            return candidate

        return Response(body=body, budget_fit=fit)

    def _render_table_stats(self, handle: str) -> Response:
        """``get(id='dc<id>', view='stats')`` (spreadsheet-tables 2) —
        per-column n / mean / std / range / empties over the table's stored
        (already evaluated) values, computed on read, never stored."""
        chunk = self.store.drafts.get_draft_chunk(handle)
        if chunk is None or chunk.retired:
            raise NotFound(
                f"draft chunk {handle!r} not found",
                next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists '
                "live chunk handles",
            )
        if chunk.chunk_kind != "table":
            raise BadInput(
                f"view='stats' applies to a chunk_kind='table' chunk — "
                f"{chunk.dc} is {chunk.chunk_kind!r}",
                next=f"{render_verb('get', 'draft', id=chunk.dc)}",
            )
        tbl = (chunk.meta or {}).get("table")
        if not isinstance(tbl, dict):
            # A pre-schema / recovered-LaTeX table still stats — read-time
            # normalisation mints nothing here (in-memory only).
            recovered = table_payload(chunk.meta or {}, chunk.text)
            if not recovered or not recovered.get("header"):
                raise BadInput(
                    f"{chunk.dc} has no recoverable table grid",
                    next=f"{render_verb('get', 'draft', id=chunk.dc)}",
                )
            tbl = normalize_table(
                {"header": recovered["header"], "rows": recovered["rows"]}
            )
        head = f"{chunk.dc}  stats ({len(tbl.get('rows') or [])} rows)\n"
        foot = table_footer_line(tbl)
        return Response(
            body=head + "\n".join(table_stats(tbl)) + (f"\n{foot}" if foot else "")
        )

    def _render_chunk(self, handle: str) -> Response:
        """Fit ranges after runtime suffix reservation to preserve continuation.

        Oversized single chunks refuse with an exact retry rather than losing
        their tail to generic byte truncation.
        """
        # Universal handles relative navigation: ``dc<id>^N`` (ancestor), ``+N``/``-N``
        # (sibling step), ``-lo..hi`` (signed span — the reading-order
        # window around the anchor). Resolved against the draft tree.
        span_read = self.store.drafts.draft_relative_span(handle, clamp_heading=True)
        rel: list[int] | None
        if span_read is not None:
            span_anchor_id, rel, span_start = span_read
        else:
            span_anchor_id, span_start = 0, 0
            rel = self.store.drafts.draft_relative_chunk_ids(handle, clamp_heading=True)
        # ``shown`` maps each window chunk to its index in the resolved run,
        # so continuation offsets survive a chunk vanishing between reads.
        shown: list[int] = []
        if rel is not None:
            if not rel:
                raise NotFound(
                    f"draft chunk {handle!r} resolves to nothing "
                    "(out of range, or no enclosing heading)",
                    next="drop the relative suffix (^ / +N / -B..A) and read "
                    'the plain handle: get {"path": "draft/get", "id": "dc<id>"}',
                )
            window = []
            for i, cid in enumerate(rel):
                if (c := self.store.drafts.get_draft_chunk(f"dc{cid}")) is not None:
                    window.append(c)
                    shown.append(i)
            if not window:
                raise NotFound(
                    f"draft chunk {handle!r} resolves to nothing (chunks vanished)",
                    next='re-read: get {"path": "draft/get", "id": "dc<id>"}',
                )
        else:
            m = _CHUNK_HANDLE.match(handle)
            if m is None:
                raise BadInput(
                    f"unparseable chunk address {handle!r}",
                    next="id='dc<chunk_id>' (or dc<id>^ / +1 / -2..3 to navigate)",
                )
            # ``get_draft_chunk`` accepts ``dc<id>`` and legacy ``¶<base58>``.
            core = ("dc" + m.group("cid")) if m.group("cid") else m.group("h")
            chunk = self.store.drafts.get_draft_chunk(core)
            if chunk is None:
                raise NotFound(
                    f"draft chunk {handle!r} not found",
                    next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists '
                    "live chunk handles",
                )
            window = [chunk]
            if chunk.chunk_kind in ("ulist", "olist") and not chunk.retired:
                # A list container carries no prose. Its items are its content.
                ids = set(self.store.drafts.draft_subtree_chunk_ids(core))
                window = [
                    c
                    for c in self.store.drafts.reading_order(chunk.ref_id)
                    if c.chunk_id in ids
                ]
        # ``sha:`` is a short prefix of the chunk's content_sha — pass it
        # back as ``edit(base_sha=…)`` for an optimistic edit that won't
        # clobber a change that landed since this read. 12 hex chars (48
        # bits) is ample to detect a change to one chunk; the full digest
        # is needlessly long on every line. ``edit`` matches by prefix, so
        # a full 64-char sha still works. A live heading also shows
        # ``span-sha:`` — the sha of its whole own-content span (heading +
        # direct body up to the first child heading), the ``base_sha`` for
        # ``edit(mode='replace-content')``.
        blocks = [
            f"{c.dc}  [{c.chunk_kind}]"
            f"{'  ⚠ RETIRED' if c.retired else ''}"
            f"  sha:{content_sha(c.text)[:12]}"
            + (
                " (base_sha=)"
                + (
                    f"  table-hash:{table_content_hash((c.meta or {})['table'])}"
                    if _table_has_stable_ids((c.meta or {}).get("table"))
                    else "  patch base= unavailable until stable row/column IDs are saved"
                )
                if c.chunk_kind == "table" and not c.retired
                else ""
            )
            + (
                f"  span-sha:{own_content_sha(c2.text or '' for c2 in span)[:12]}"
                if c.chunk_kind == "heading"
                and not c.retired
                and (span := self.store.drafts.block_own_chunks(c))
                else ""
            )
            + f"\n{_chunk_display_text(c)}"
            for c in window
        ]

        def notices(sub: list[DraftChunk]) -> str:
            """Retirement, dangling-ref and tombstone warnings for ``sub``."""
            out = ""
            if any(c.retired for c in sub):
                # A retired chunk stays readable by direct handle (gripe 49153)
                # but is no longer part of the draft — without this notice a
                # reader can't tell why search/reading-order/export skip text
                # they can plainly see (gr192827 finding 8).
                out += (
                    "\n\n⚠ RETIRED chunk(s) above: no longer part of the draft — "
                    "excluded from reading order, search (all modes), and export. "
                    "A live replacement may exist; read the enclosing section."
                )
            for chunk in sub:
                if chunk.retired:
                    out += self._retirement_notice(chunk)
            sub_text = "\n\n".join(c.text for c in sub)
            out += _draft_lint.dangling_finding_hint(self.store, sub_text)
            out += _draft_lint.dangling_chunk_hint(self.store, sub_text)
            out += _draft_lint.tombstone_chunk_hint(self.store, sub_text)
            return out

        if window[0].chunk_kind == "table":
            blocks[0] = "Record header identifies the parent draft.\n" + blocks[0]
        body = "\n\n".join(blocks) + notices(window)
        if len(window) == 1:
            if not window[0].retired:
                # ``descendant_chunk_ids`` counts live only, and the span
                # it points at resolves live-only too — on a retired chunk
                # the hint dangles (``_retired_container_lines`` covers the
                # subtree instead).
                body += self._children_hint(window[0])
            body += self._fisheye_affordance()

        span_anchor = f"dc{span_anchor_id}" if span_read else window[0].dc
        if span_read is None:
            span_start = 0
        if len(shown) != len(window):
            shown = list(range(len(window)))  # list expansion: window order
        last_index = shown[-1]

        def fit(cap: int) -> str:
            if body_bytes(body) <= cap:
                return body
            for keep in range(len(blocks) - 1, 0, -1):
                last = window[keep - 1]
                nxt = shown[keep - 1] + 1
                candidate = (
                    "\n\n".join(blocks[:keep])
                    + notices(window[:keep])
                    + f"\n\n… window cut at {last.dc}: showed {keep} of "
                    f"{len(window)} chunks\nnext: "
                    f"{render_verb('get', 'draft', id=f'{span_anchor}{span_start + nxt:+d}..{span_start + last_index}')}"
                )
                if body_bytes(candidate) <= cap:
                    return candidate
            raise ResultBudgetExceeded(
                f"draft chunk {window[0].dc} cannot fit whole under the "
                f"{cap}-byte result budget; no chunks shown",
                next=_table_read_hint(window[0].dc)
                if window[0].chunk_kind == "table"
                else (
                    "increase PRECIS_MAX_BODY_BYTES and "
                    "PRECIS_TOOL_RESULT_CONTEXT_BYTES, then retry "
                    f"{render_verb('get', 'draft', id=handle)}"
                ),
            )

        # Plain list handles expand to their items too. Every chunk read must
        # use the same whole-chunk fitter, including single chunks with large
        # recovery/children footers; the generic line fitter loses their tails.
        # gr739333: a draft-chunk window frames as the draft's record
        # (tier (a) — an authored record read); the budget-fit page
        # frames identically.
        frame = lambda text: record_frame.frame_eye_read(  # noqa: E731
            self.store, window[0].dc, text
        )
        return Response(body=frame(body), budget_fit=lambda cap: frame(fit(cap)))

    def _retirement_notice(self, chunk: DraftChunk) -> str:
        """Show the retirement event and a recipe for copying the lost text."""
        drafts = self.store.drafts
        ev = drafts.retirement_event(chunk.chunk_id)
        lines = [f"Retirement of {chunk.dc}"]
        cascade = False
        if ev is None:
            lines[0] += " — no retirement event logged."
        else:
            mode = ev["source"].get("mode")
            cascade = mode == "cascade"
            ts = ev["ts"].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            lines[0] += f" — retired {ts}"
            if ev["via"] == "ancestor":
                root = handle_registry.format_handle(
                    chunk.kind, ev["chunk_id"], chunk=True
                )
                lines[0] += f" with its ancestor {root}"
            if mode:
                lines[0] += f" (mode={mode})"

        ref = self.store.get_ref(kind=chunk.kind, id=chunk.ref_id)
        if ref is None:
            lines.append("Restore the draft before re-adding its chunks.")
            return "\n\n" + "\n".join(lines)

        parent = (
            drafts.get_draft_chunk(
                handle_registry.format_handle(
                    chunk.kind, chunk.parent_chunk_id, chunk=True
                ),
                kind=chunk.kind,
            )
            if chunk.parent_chunk_id is not None
            else None
        )
        if parent is not None and parent.retired:
            if (
                cascade
                and not parent.text.strip()
                and parent.chunk_kind
                not in (
                    "ulist",
                    "olist",
                )
            ):
                lines.append(
                    f"Read {render_verb('get', chunk.kind, id=parent.dc)} for "
                    "the recovery recipe for this textless parent and its contents."
                )
                return "\n\n" + "\n".join(lines)
            lines.append(
                f"Read {render_verb('get', chunk.kind, id=parent.dc)} to recover the "
                f"parent first. Use its live replacement handle as restored_{parent.dc} "
                "below. If its recipe already includes this chunk, follow that recipe once."
            )
            at: dict[str, Any] = {"into": f"restored_{parent.dc}", "last": True}
        else:
            at = {"after": chunk.dc}

        descendants = drafts.cascade_retired_descendants(chunk) if cascade else []
        lines.extend(
            self._retired_container_lines(chunk, descendants, ref.slug or ref.id, at)
        )
        return "\n\n" + "\n".join(lines)

    def _retired_container_lines(
        self,
        chunk: DraftChunk,
        descendants: list[DraftChunk],
        draft_id: str | int,
        at: dict[str, Any],
    ) -> list[str]:
        """Emit typed puts in source order, with children attached to new handles."""
        children: dict[int, list[DraftChunk]] = {}
        for child in descendants:
            if child.parent_chunk_id is not None:
                children.setdefault(child.parent_chunk_id, []).append(child)

        steps: list[str] = []

        def list_markdown(container: DraftChunk, depth: int = 0) -> list[str]:
            """The container's items as markdown bullet lines, nested lists
            indented under their item — the one shape a list put accepts."""
            marker = "-" if container.chunk_kind == "ulist" else "1."
            lines: list[str] = []
            for item in children.get(container.chunk_id, []):
                if item.chunk_kind != "item":
                    continue
                item_text = " ".join(item.text.split())
                if item_text:
                    lines.append(f"{'  ' * depth}{marker} {item_text}")
                for sub in children.get(item.chunk_id, []):
                    if sub.chunk_kind in ("ulist", "olist"):
                        lines.extend(list_markdown(sub, depth + 1))
            return lines

        def restore(node: DraftChunk, placement: dict[str, Any]) -> dict[str, Any]:
            kids = children.get(node.chunk_id, [])
            text = node.text
            if node.chunk_kind in ("ulist", "olist"):
                # A list container carries no prose, and the put refuses one
                # without bullets: its items travel inside one markdown put,
                # which mints the container and its items together.
                bullets = list_markdown(node)
                if not bullets:
                    return placement
                block = "\n".join(bullets)
                new_handle = f"restored_{node.dc}"
                steps.append(
                    f"{new_handle} = "
                    + render_verb(
                        "put",
                        node.kind,
                        id=draft_id,
                        chunk_kind=node.chunk_kind,
                        text=block,
                        at=placement,
                    )
                )
                # Anything under the container that is not an item or a
                # nested list would be lost with the markdown; put it after.
                after: dict[str, Any] = {"after": new_handle}
                for child in kids:
                    if child.chunk_kind not in ("item", "ulist", "olist"):
                        after = restore(child, after)
                return after
            if not text.strip():
                text = next(
                    (
                        e["prev_text"]
                        for e in self.store.drafts.chunk_events(node.chunk_id)
                        if (e["prev_text"] or "").strip()
                    ),
                    "",
                )
            if text:
                new_handle = f"restored_{node.dc}"
                steps.append(
                    f"{new_handle} = "
                    + render_verb(
                        "put",
                        node.kind,
                        id=draft_id,
                        chunk_kind=node.chunk_kind,
                        text=text,
                        at=placement,
                    )
                )
                child_at: dict[str, Any] = {"into": new_handle, "last": True}
                for child in kids:
                    child_at = restore(child, child_at)
                return {"after": new_handle}

            # A textless wrapper has no payload to put. Its children take its slot.
            for child in kids:
                placement = restore(child, placement)
            return placement

        restore(chunk, at)
        if not steps:
            return [
                "No recoverable text found. Read view='history' for the recorded events."
            ]
        return [
            "Restore text with these puts in order. For each restored_* variable, "
            "use the new chunk handle from that put's acknowledgment.",
            *steps,
        ]

    def _children_hint(self, chunk: Any) -> str:
        """Pointer on a single-chunk read when the chunk has live children:
        the plain get renders the addressed chunk alone, so a heading (or
        any parent) otherwise reads as though the section ended at its
        lead-in — the bullets and closing line needed a second call to
        discover (gr514228). Names the span read whose window covers the
        subtree in DFS order (a node's descendants are contiguous in
        reading order, so ``-0..K`` lands exactly on them)."""
        kids = self.store.drafts.descendant_chunk_ids(chunk.chunk_id)
        if not kids:
            return ""
        return (
            f"\n\n→ {chunk.dc} has {len(kids)} live child chunk(s) not shown "
            f"here — {render_verb('get', 'draft', id=f'{chunk.dc}-0..{len(kids)}')} reads "
            "the whole subtree inline"
        )

    def _fisheye_affordance(self) -> str:
        """Advertise the neighborhood render on the plain chunk read — the
        *unprompted-discovery* channel for fisheye. A process
        that just reads a bare chunk learns, at the point of relevance, that
        it can get the node in context without having to already know the
        feature exists or go searching the skill index. Gated to
        single-chunk reads (``_render_chunk`` only calls this when
        ``len(window) == 1``): the footer text says "this node" (singular),
        wrong for a multi-chunk reading window, and a window read already
        asked for surrounding context, so advertising fisheye there is
        redundant."""
        return (
            "\n\n→ extent='fisheye' renders this node with its neighbourhood "
            "(nearby chunks + section path); extent='fisheye+1hop' also shows "
            "what it references. extent= is the one door on every kind's get. "
            "skill: precis-fisheye-help"
        )

    # ``_dangling_*_tokens``/``_newly_dangling`` proxy ``_draft_lint`` (the
    # ``*_hint`` formatters that used to sit alongside them moved there
    # outright) — kept here as the stable attribute `precis_web/routes/
    # drafts.py`'s inline-editor save-gate and `tests/test_draft_handler.py`
    # reach into directly.
    def _dangling_finding_tokens(self, text: str) -> list[str]:
        """The ``finding #slug`` markers in ``text`` that resolve to no live
        finding ref. See :func:`~precis.draft.lint.
        dangling_finding_tokens`."""
        return _draft_lint.dangling_finding_tokens(self.store, text)

    def _dangling_chunk_tokens(self, text: str) -> list[str]:
        """The ``[<handle>]`` references in ``text`` that resolve to
        nothing. See :func:`~precis.draft.lint.
        dangling_chunk_tokens`."""
        return _draft_lint.dangling_chunk_tokens(self.store, text)

    def _tombstone_chunk_tokens(self, text: str) -> list[tuple[str, int]]:
        """``[<handle>]`` references naming a real ref that has been
        soft-deleted (gr265228). See :func:`~precis.draft.lint.
        tombstone_chunk_tokens` — reported distinctly from
        ``_dangling_chunk_tokens``' "resolves to nothing at all"."""
        return _draft_lint.tombstone_chunk_tokens(self.store, text)

    def _newly_dangling(
        self, new_text: str, old_text: str
    ) -> tuple[list[str], list[str]]:
        """``(newly-broken chunk-ref tokens, newly-broken finding slugs)``.
        See :func:`~precis.draft.lint.newly_dangling` — the
        shared core of the inline-editor validation gate
        (`me694007`)."""
        return _draft_lint.newly_dangling(self.store, new_text, old_text)

    def _raise_on_new_dangling_refs(self, new_text: str, old_text: str = "") -> None:
        """Hard gate on the ``put``/``edit`` text paths, BEFORE the write
        lands: ``BadInput`` when this write *introduces* a handle-shaped
        ``[…]`` reference that resolves to nothing at all (a numeric id or
        typo'd handle — a dead link the moment it's written). The MCP twin
        of the web inline editor's 422 save-gate. Everything softer stays
        an advisory hint: tombstones (gr265228), ``finding #slug``
        placeholders, and dead refs already present in ``old_text``."""
        bad = _draft_lint.newly_unresolvable_tokens(self.store, new_text, old_text)
        if not bad:
            return
        toks = ", ".join(f"[{h}]" for h in bad)
        raise BadInput(
            f"unresolved reference(s): {toks} — each is handle-shaped but "
            "resolves to nothing, so it would be a dead link from the moment "
            "it lands. Nothing was written. Use a handle that resolves (a "
            "chunk `dc<id>`, memory `me<id>`, paper chunk `pc<id>`, … — copy "
            "it from search/get output), or drop the reference. For a "
            "deliberate forward reference, write `finding #<slug>` instead "
            "(advisory placeholder, never a block).",
            next="copy the handle from search/get output, then retry the write",
        )

    def _render_toc(
        self, *, ref: Any = None, root_handle: str | None = None
    ) -> Response:
        """The heading skeleton — whole draft, or the subtree under a
        heading (`view='toc'` at any hierarchy level). Computed §-numbers,
        with each heading's gist/keywords when a worker has produced them."""
        if root_handle is not None:
            chunk = self.store.drafts.get_draft_chunk(root_handle)
            if chunk is None:
                raise NotFound(
                    f"draft heading {root_handle} not found",
                    next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists '
                    "live heading handles",
                )
            entries = self.store.drafts.draft_toc(chunk.ref_id, root_handle=root_handle)
            header = f"# TOC under {chunk.dc}: {chunk.text}"
        else:
            entries = self.store.drafts.draft_toc(ref.id)
            header = f"# {ref.title} — table of contents"
        if not entries:
            return Response(body=f"{header}\n\n(no sub-headings yet)")
        # TOON table (TOON output — the house format for tabular tool output).
        # `level` (tree depth) conveys hierarchy since TOON is flat; the
        # stable `¶handle` is the address the agent navigates/edits by.
        # Display §-numbers are positional (computed at render/export, not
        # here — they'd rot on reorder and aren't a valid handle).
        rows = [
            {
                "handle": e.dc,
                "level": e.depth,
                "title": e.title,
                "gist": e.gist or (", ".join(e.keywords[:6]) if e.keywords else ""),
            }
            for e in entries
        ]
        table = render_agent_table(rows, schema=["handle", "level", "title", "gist"])
        return Response(body=f"{header}\n\n{table}")

    def _render_cite_counts(self, ref_id: int, args: dict[str, Any]) -> Response:
        """Count literal finding markers, including repeats.

        Live reading order keeps section membership aligned with chunk moves
        and excludes retired chunks and their descendants.
        """
        handles = args.get("handles")
        section = args.get("by_section")
        if (
            args.keys() - {"handles", "by_section"}
            or not isinstance(handles, list)
            or not handles
            or any(
                not isinstance(handle, str) or not re.fullmatch(r"fi[0-9]+", handle)
                for handle in handles
            )
            or (
                "by_section" in args
                and (
                    not isinstance(section, str)
                    or not re.fullmatch(r"dc[0-9]+", section)
                )
            )
        ):
            raise BadInput(
                "view='cites' needs a nonempty handles list of fi handles "
                "and optionally a by_section dc heading handle",
                next='get {"path": "draft/get", "id": "<slug>", "view": "cites", "handles": ["fi123"], "by_section": "dc456"}',
            )

        counts = dict.fromkeys(handles, 0)
        inside = counts.copy()
        section_found = False
        active_depth = None
        for chunk in self.store.drafts.reading_order(ref_id):
            if active_depth is not None and chunk.depth <= active_depth:
                active_depth = None
            if (
                section is not None
                and chunk.chunk_kind == "heading"
                and chunk.dc == section
            ):
                section_found = True
                active_depth = chunk.depth
            for handle in re.findall(r"\[(fi[0-9]+)\]", chunk.text):
                if handle in counts:
                    counts[handle] += 1
                    if active_depth is not None:
                        inside[handle] += 1

        if section is not None and not section_found:
            raise BadInput(
                f"{section} is not a live heading in this draft",
                next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists live headings',
            )
        rows = []
        for handle, total in counts.items():
            row: dict[str, str | int] = {"handle": handle, "total": total}
            if section is not None:
                row.update(in_section=inside[handle], elsewhere=total - inside[handle])
            rows.append(row)
        header = (
            f"# Finding citations under {section} vs elsewhere"
            if section
            else "# Finding citations"
        )
        schema = ["handle", "total"]
        if section is not None:
            schema.extend(("in_section", "elsewhere"))
        return Response(body=f"{header}\n\n{render_agent_table(rows, schema=schema)}")

    def _render_wordcount(
        self, *, ref: Any = None, root_handle: str | None = None
    ) -> Response:
        """Per-section word counts vs targets (proposal writing).

        Counts visible prose words (paragraphs / asides — not headings,
        equations, figures, tables, code, or glossary terms; inline
        reference markers stripped) per heading subtree, and renders an
        over/under/ok verdict against each heading's
        ``meta.word_target``. The planner self-checks length here mid-
        write; the human sees the same numbers in the reader.

        Whole-draft (``view='wordcount'`` on the slug) or a single
        section subtree (on a ``dc<heading>`` handle)."""
        from precis.utils.wordcount import aggregate_word_counts

        root = None
        if root_handle is not None:
            root = self.store.drafts.get_draft_chunk(root_handle)
            if root is None:
                raise NotFound(
                    f"draft heading {root_handle} not found",
                    next='get {"path": "draft/get", "id": "<slug>", "view": "toc"} lists '
                    "live heading handles",
                )
            if root.chunk_kind != "heading":
                raise BadInput(
                    f"wordcount scope must be a heading; {root.dc} is a "
                    f"{root.chunk_kind}",
                    next='get {"path": "draft/get", "id": "<slug>", "view": "wordcount"}',
                )
            ref_id = root.ref_id
            header = f"# words under {root.dc}: {root.text}"
        else:
            ref_id = ref.id
            header = f"# {ref.title} — word counts"

        chunks = self.store.drafts.reading_order(ref_id)
        # Scope to the heading's DFS subtree when a root is given: the
        # contiguous run after the root whose depth exceeds the root's,
        # plus the root itself (standard DFS subtree property).
        if root is not None:
            scoped: list[Any] = []
            collecting = False
            root_depth = 0
            for c in chunks:
                if c.chunk_id == root.chunk_id:
                    collecting = True
                    root_depth = c.depth
                    scoped.append(c)
                    continue
                if collecting:
                    if c.depth <= root_depth:
                        break
                    scoped.append(c)
            chunks = scoped

        report = aggregate_word_counts(chunks)
        if not report.sections:
            body = (
                f"{header}\n\ntotal: {report.total} words, "
                f"{report.total_chars} chars\n\n(no sections yet)"
            )
            return Response(body=body)

        rows = []
        has_chars = any(s.char_target is not None for s in report.sections)
        for sc in report.sections:
            if sc.target is None:
                target_s = "—"
            else:
                target_s = f"{sc.target[0]}–{sc.target[1]}"
            rows.append(
                {
                    "handle": handle_registry.format_handle(
                        "draft", sc.chunk_id, chunk=True
                    ),
                    "title": sc.title,
                    "words": sc.words,
                    "target": target_s,
                    "verdict": sc.verdict,
                }
            )
            if has_chars:
                rows[-1].update(
                    {
                        "chars": sc.chars,
                        "char_target": (
                            "—"
                            if sc.char_target is None
                            else f"{sc.char_target[0]}–{sc.char_target[1]}"
                        ),
                        "char_verdict": sc.char_verdict,
                    }
                )
        schema = ["handle", "title", "words", "target", "verdict"]
        if has_chars:
            schema += ["chars", "char_target", "char_verdict"]
        table = render_agent_table(rows, schema=schema)
        flagged = [s for s in report.sections if s.verdict in ("under", "over")]
        trailer = f"\n\ntotal: {report.total} words, {report.total_chars} chars"
        cflagged = [s for s in report.sections if s.char_verdict in ("under", "over")]
        if cflagged:
            names = ", ".join(
                f"{s.title or '(untitled)'} ({s.char_verdict} {s.chars} chars)"
                for s in cflagged[:6]
            )
            trailer += f"\n⚠ {len(cflagged)} section(s) off char target: {names}"
        if flagged:
            names = ", ".join(
                f"{s.title or '(untitled)'} ({s.verdict})" for s in flagged[:6]
            )
            trailer += f"\n⚠ {len(flagged)} section(s) off target: {names}"
        return Response(body=f"{header}\n\n{table}{trailer}")
