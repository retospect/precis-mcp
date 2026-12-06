"""Shared base class for numeric-id ref kinds.

Memory was the first instance; more followed (todo, gripe,
anki, conv) plus a couple of slug variants. The CRUD shape is
nearly identical for all of them — only the kind name, default tags,
landing/list views, and a small render hook differ.

Subclass contract:

    Required class attributes
        spec: ClassVar[KindSpec]   — kind metadata (name, description …)
        kind: ClassVar[str]         — duplicates spec.kind for terseness

    Optional overrides
        corpus_slug: ClassVar[str]                     — default 'default'
        batch_ids: ClassVar[bool]                      — get/tag/link take id=[...], edit too where the
                                                         kind has one (default False)
        default_tags_on_create: ClassVar[tuple[str,…]] — applied to every put-create
        sense:                                         — singular noun for messages

    Optional method overrides
        _render_one(ref, tags)             — body of a single-ref read
        _render_search_hit(ref, rank, …)   — line in search output
        _list_view(view)                   — handle path views like '/recent'

The base provides ``get`` / ``search`` / ``put`` exactly as v1's
MemoryHandler did. Subclasses that need fancier behaviour (e.g. `anki`'s
cloze-markup handling) override the relevant hook.

Queryless gripe/todo/quest status/tag browse accepts recency and
priority. Runtime keeps these reads out of query-based source search;
priority ordering runs before SQL pagination, with unset priority at 5
and ref-id ties. A kind picks its default browse order
(``browse_default_sort``) and its PRIO tie-break (``prio_order_by``);
gripe browses by PRIO, oldest first, with an age summary line.

Lifecycle browse defaults to live rows without changing ranked defaults:
explicit status/tags or ``status='*'`` include terminal history. The
shared list/count SQL excludes terminal tags before paging and reports
their exact hidden count. Rows expose real state from a bulk tag read;
alerts retain alert-state tags. Closing/tag cleanup belongs to the write
owner, never to a browse request.

Row tag-prefix overrides travel as call arguments because handler instances
serve concurrent requests. Batch summaries reuse their bulk tag read and
append selected open-tag chips only when requested, preserving the compact
default and the existing lifecycle fields. Compact batch list/ids reads
reuse the listing renderer and allow 300 IDs because each result is one
line; block reads and edits retain the 50-ID bound; tag writes take 300
(a deck move re-files a whole set of cards). The batch summary
truncates titles at the list-view budget; a batch that cut a title names
``view='titles'`` — the full-title batch read (gr685126).
"""

from __future__ import annotations

import dataclasses
import logging
import re
from collections.abc import Callable, Collection
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any, ClassVar

from psycopg import Connection
from psycopg.errors import QueryCanceled

from precis import slice_tokens, word_handle_session, worktree_server
from precis._result_budget import (
    body_bytes,
    coerce_stated_cap,
    explicit_read_cap,
    size_cell,
)
from precis.corrected_call import retry_call
from precis.dispatch import Hub, InitError
from precis.errors import (
    BadInput,
    Gone,
    Internal,
    NotFound,
    PrecisError,
    ResultBudgetExceeded,
    Unsupported,
    nearest_option,
)
from precis.handle_words import to_words2
from precis.handlers._eye import is_eye_view
from precis.handlers._prio_tag import prio_display
from precis.handlers._raw_render import _RAW_META_ELIDE_CHARS as _RAW_META_ELIDE_CHARS
from precis.handlers._raw_render import render_raw
from precis.handlers._request_state import RequestState
from precis.handlers._tag_redirect import redirect_long_tag_values
from precis.jobrows.live import outside as jobrow_live_outside
from precis.mcpd.verbcall import render_verb
from precis.protocol import Handler, KindSpec
from precis.response import Response
from precis.store import (
    SEMANTIC_DISTANCE_FLOOR,
    Link,
    Ref,
    Tag,
)
from precis.store._links_ops import canonical_relation
from precis.store._search_cut import (
    fixed_floors_enabled,
    fold_enabled,
    semantic_fold_distance,
)
from precis.store._tag_filter import is_speculative_tag, tag_filter_echo
from precis.store.types import _KIND_STATUS_VALUES, EdgeProposal
from precis.utils import handle_registry, record_frame, search_trace, tag_chips
from precis.utils.embed_query import query_vec_for
from precis.utils.eye_batch import EyeFocus
from precis.utils.idem import (
    idem_lock_key,
    key_on_ref,
    normalize_key,
    ref_id_for_key,
)
from precis.utils.link_tag_ops import (
    _DEFAULT_RELATION,
    guard_add_link,
    guard_and_route_contradicts_disputes,
    link_why_suffix,
    require_link_target,
    require_tag_ops,
    resolve_add_link,
    validate_link_mode,
    validate_relation,
)
from precis.utils.link_target import (
    canonical_python_target,
    check_python_alias,
    mint_lazy_link_target,
    parse_link_target,
)
from precis.utils.match_all import fold_match_all_q
from precis.utils.next_block import render_next_section
from precis.utils.ref_hybrid import fused_ref_hits
from precis.utils.ref_miss import raise_ref_miss
from precis.utils.search_header import format_search_headline
from precis.utils.search_merge import (
    SearchHit,
    distance_as_similarity,
    ref_hits_to_search_hits,
    scores_are_distances,
)
from precis.utils.time_span import SPAN_FORMS, span_ago

log = logging.getLogger(__name__)

# Filler first-line shapes the first-line-discipline nudge flags — a
# leading "Notes on…" / "Re:" / "Memory about…" means the writer led
# with the topic instead of the conclusion. See the precis-firstline-help
# skill. Anchored at start-of-string; matched against the first body line.
_FILLER_FIRST_LINE = re.compile(
    r"^\s*(notes?\s+on\b|memory\s+about\b|re:|thoughts?\s+on\b"
    r"|about\s+the\b|summary\s+of\b)",
    re.IGNORECASE,
)

# Views every numeric-ref kind picks up for free. Subclasses with
# additional views should override `get()` to layer their dispatch
# on top, or — when we land per-kind view registries — extend
# this tuple via a class-level hook.
#: ``retired`` (gr548660) is a base view too — the opt-in tombstone
#: read every numeric kind shares through ``NumericRefHandler.get`` —
#: so subclass view gates (``view not in _BASE_VIEWS``) pass it through
#: instead of refusing it as unknown. ``meta``/``tags`` (gr613470) are
#: the per-ref reads agents kept guessing (~70 refused get calls / 30d
#: across todo, paper, job, quest, gripe — a local PreToolUse hint
#: advertised exactly ``get(kind, id, view='meta'|'tags')``); kinds that
#: already gave the spelling an own reading keep it — todo/quest/pres/
#: taxon 'meta', job's ``'meta'→'raw'``, gripe's ``'tags'→None`` —
#: those branches run ahead of the base dispatch (todo's ``'tags'→None``
#: fold came out under gr752798 — the tag-set read is the bounded one a
#: many-todo caller asks for). ``full`` (gr676930) is the family-wide
#: complete-read
#: spelling promised by the get description; on the base dispatch it
#: renders the bare get (card + body), the fullest read a base kind
#: has. Kinds with their own fuller ``full`` (todo, gripe, job, alert's
#: ``'full'→'detail'``, memory's alias fold) intercept it before the
#: base dispatch and keep their reading.
_BASE_VIEWS: tuple[str, ...] = (
    "links",
    "dependants",
    "log",
    "raw",
    "history",
    "diff",
    "retired",
    "meta",
    "tags",
    "full",
)

#: Batch ``get`` views that mean the default summary block per id.
_BATCH_SUMMARY_VIEWS = frozenset({"title", "index"})

# Most ids one block ``get`` call takes as ``id=[...]`` on a kind with
# ``batch_ids = True``. Sized to the measured loops it replaces (runs of
# 38-154 singleton calls, surface-review pass #1 2026-09-29) while
# keeping one batch ``get`` render on the order of a search page. The
# draft ``terms=[...]`` batch write reuses it for the same reason.
BATCH_ID_CAP = 50
COMPACT_BATCH_ID_CAP = 300


def _id_batch_next(
    verb: str, kind: str, ids: list[Any], *, cap: int = BATCH_ID_CAP, **params: Any
) -> str:
    """The ``next=`` for an over-cap ``id=[...]`` refusal: the same call
    re-issued as batches of ``cap`` ids (gr547806 — ``split into calls of 50
    or fewer`` told the shape but not the split, and sessions re-issued the
    whole list). ``params`` are the call's other arguments, written after
    ``id``; one that is ``None`` is left out."""
    return "; ".join(
        render_verb(verb, kind, id=ids[i : i + cap], **params)
        for i in range(0, len(ids), cap)
    )


# Summary budget for the TOON list view's first-line cell. Memories
# written before the SOUL's first-line discipline landed are often a
# single ~400-word paragraph with no newlines; without a cap the
# whole body lands in the summary cell and the table becomes
# unreadable. Cap at the first sentence terminator within budget;
# fall back to a hard char cut + ellipsis.
_SUMMARY_MAX_CHARS = 180
_SENTENCE_TERMINATORS = (". ", "! ", "? ")


# ``view='count'`` (gr472990): ``group_by=`` facet spellings — ``state``
# (the ref's ``STATUS:*`` tag), ``meta.<key>`` (``refs.meta`` scalar), and
# ``tag:<axis>`` (closed axis when the axis is all-caps, open ``prefix:*``
# tags otherwise). Comma-separated or a list.
_COUNT_GROUP_BY_META = re.compile(r"^meta\.([A-Za-z_][A-Za-z0-9_]*)$")
_COUNT_GROUP_BY_TAG = re.compile(r"^tag:([A-Za-z][A-Za-z0-9_-]*)$")
#: An open-axis ``LIKE 'prefix:%'`` stays safe under ``_like_escape``;
#: the charset admits ``_``, which LIKE would otherwise read as "any char".
_COUNT_MAX_FACETS = 3
#: Facet rows rendered per group_by — past this the answer is a dump, not
#: a count. The store caps the GROUP BY at the same bound.
_COUNT_GROUP_LIMIT = 200

#: Byte budget for the hidden-group names spelled inside the ``other:``
#: tail on ``view='count'`` (gr592971). The tail's ``next:`` page call
#: enumerates every hidden group, so the names here are a preview, not
#: the enumeration — capped so a 200-group tail can't crowd out the
#: facet rows themselves.
_COUNT_OTHER_NAMES_BUDGET = 1200
#: The overflow facet line (:meth:`NumericRefHandler._facet_line`) lists
#: groups biggest-first until they cover this share of the filtered set…
FACET_LINE_COVERAGE = 0.9
#: …or this many groups, whichever comes first. A group cell is ~8 tokens
#: against ~500-1000 of per-call overhead, so a wide line beats a second
#: call (branching-factor optimum ≈ 30-45); 20 stays well under it. Not
#: measured — tune against real agent narrowing behaviour.
FACET_LINE_MAX_GROUPS = 20

#: A universal handle token (``me474312``, ``td12``) inside free text —
#: the delete ``reason='merged into me474312'`` breadcrumb the Gone
#: tombstone read follows (gr503546).
_HANDLE_TOKEN = re.compile(r"\b([a-z]{2}\d+)\b")

#: An ``args={'id_min'/'id_max'}`` range materialized into the ranked
#: paths' ``include_ref_ids`` channel is capped: an ANY() array this
#: size still executes, but past it the caller wants the listing anyway
#: (gr514477).
_ID_RANGE_HITS_CAP = 20_000


def _parse_id_range(
    id_min: Any, id_max: Any, *, kind: str
) -> tuple[int | None, int | None]:
    """Validate an ``id_min``/``id_max`` bound pair → ints.

    Each bound is optional on its own (a lone ``id_min`` is the
    "since-id" the gripe asked for, gr514477); both must be integers,
    and a present pair must not be inverted.
    """

    def _bound(value: Any, name: str) -> int | None:
        if value is None:
            return None
        try:
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                raise ValueError
            return int(value)
        except ValueError:
            raise BadInput(
                f"{name}= must be an integer id, got {value!r}",
                next=f"{render_verb('search', kind, **{name: '<id>'})}",
            ) from None

    lo, hi = _bound(id_min, "id_min"), _bound(id_max, "id_max")
    if lo is not None and hi is not None and lo > hi:
        raise BadInput(
            f"id_min={lo} is greater than id_max={hi}",
            next=f"{render_verb('search', kind, id_min=hi, id_max=lo)}",
        )
    return lo, hi


def _parse_window_bound(value: Any, field: str) -> datetime | None:
    """Parse a ``since=``/``until=`` bound into a tz-aware datetime.

    Same contract as the source-search primitive's parser
    (:meth:`precis.runtime.search.SearchMixin._parse_search_date`): an ISO
    date or full ISO timestamp, or a relative span (``30m`` / ``2h`` /
    ``3d`` / ``1w`` — "now minus that long", gr735598 — the spelling the
    job handler already took via its own pre-parser, now shared by every
    count view, closed window and ingest bound that reads a raw string
    here); a naive value is assumed UTC; an offset-aware value is
    *normalized* to UTC so a ``Z``-labelled echo downstream can't print
    the offset hour as UTC; ``until`` is exclusive. Raises
    :class:`BadInput` on an unparseable string.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif (ago := span_ago(str(value))) is not None:
        dt = ago
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip())
        except ValueError as exc:
            raise BadInput(
                f"{field}= must be {SPAN_FORMS}, got {value!r}",
                next=f"{field}='30m' or '2026-10-01' or '2026-10-01T00:00:00Z'",
            ) from exc
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _parse_count_facets(group_by: Any) -> list[tuple[str, str]]:
    """Parse ``group_by=`` into store facet specs ``(kind, key)``.

    ``'state'``/``'status'`` → the ``STATUS`` tag axis; ``meta.<key>`` →
    a ``refs.meta`` JSONB scalar; ``tag:<axis>`` → a closed namespace
    when all-caps (``tag:STATUS``) or an open ``prefix:*`` tag family
    otherwise (``tag:area``); ``'fulltext'`` → the ref's body state
    (``full-text``/``card-only``/``stub``, gr518168); ``'touched'`` →
    last-touched recency buckets (``<=7d`` / ``<=30d`` / ``>30d``,
    gr538072). Comma-separated
    string or list; order is preserved (rendered left-to-right as
    ``a | b`` groups). Raises :class:`BadInput` on an unrecognized term
    rather than silently counting the wrong axis.
    """
    if group_by is None:
        return []
    raw = group_by if isinstance(group_by, list) else str(group_by).split(",")
    out: list[tuple[str, str]] = []
    for tok in raw:
        t = str(tok).strip()
        if not t:
            continue
        if t in ("state", "status"):
            spec = ("axis", "STATUS")
        elif t == "fulltext":
            spec = ("fulltext", "")
        elif t == "touched":
            spec = ("touched", "")
        elif m := _COUNT_GROUP_BY_META.match(t):
            spec = ("meta", m.group(1))
        elif m := _COUNT_GROUP_BY_TAG.match(t):
            axis = m.group(1)
            spec = ("axis", axis) if axis.isupper() else ("open_axis", axis)
        else:
            raise BadInput(
                f"unknown group_by term {t!r}",
                options=["state", "meta.<key>", "tag:<axis>", "fulltext", "touched"],
                next=(
                    'e.g. "group_by": "meta.job_type,state" or '
                    "'tag:area' — comma-separated, max "
                    f"{_COUNT_MAX_FACETS} facets"
                ),
            )
        if spec not in out:
            out.append(spec)
    if len(out) > _COUNT_MAX_FACETS:
        raise BadInput(
            f"group_by= takes at most {_COUNT_MAX_FACETS} facets, got {len(out)}",
            next="drop a facet — wide cross products aren't readable anyway",
        )
    return out


_COUNT_AGG_GRAMMAR = (
    "agg='<avg|sum|min|max>:meta.<key>[.<key>…][,…]' with view='count' and group_by="
)
_COUNT_AGG_TERM = re.compile(
    r"(avg|sum|min|max):meta\.([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*)"
)


def _require_count_agg_view(agg: Any, view: str | None) -> None:
    if agg is not None and view != "count":
        raise BadInput("agg= applies only to view='count'", next=_COUNT_AGG_GRAMMAR)


def _parse_count_aggs(agg: Any, facets: list[tuple[str, str]]) -> list[tuple[str, str]]:
    if agg is None:
        return []
    if not facets or not isinstance(agg, str):
        raise BadInput("agg= requires group_by= and a string", next=_COUNT_AGG_GRAMMAR)
    out = []
    for term in agg.split(","):
        match = _COUNT_AGG_TERM.fullmatch(term.strip())
        if match is None:
            raise BadInput(f"invalid aggregate {term!r}", next=_COUNT_AGG_GRAMMAR)
        spec = (match[1], match[2])
        if spec not in out:
            out.append(spec)
    return out


def _count_agg_cells(
    aggs: list[tuple[str, str]], values: tuple[tuple[float | None, int], ...]
) -> str:
    return "".join(
        f" · {fn}(meta.{path})={value if value is None else format(value, '.15g')} (n={n})"
        for (fn, path), (value, n) in zip(aggs, values, strict=True)
    )


def _count_facet_label(spec: tuple[str, str]) -> str:
    """Header label for one facet spec: ``meta.job_type``/``state``/``tag:area``."""
    ftype, key = spec
    if ftype == "meta":
        return f"meta.{key}"
    if ftype == "fulltext":
        return "fulltext"
    if ftype == "touched":
        return "touched"
    if key == "STATUS":
        return "state"
    return f"tag:{key}"


def _count_facet_null_label(spec: tuple[str, str]) -> str:
    """Rendered bucket for a ref with no value on this facet.

    Tag facets read ``(untagged)`` — gr538072's ``tag:SPACE`` count had
    the ~10.8k untagged dream nodes landing in a ``(none)`` bucket that
    read as a null-value artifact rather than "every memory with no
    SPACE tag". ``(none)`` stays for meta/fulltext — a missing scalar
    there isn't an untagged state."""
    return "(untagged)" if spec[0] in ("axis", "open_axis") else "(none)"


def _count_group_label(
    vals: tuple[str | None, ...],
    facets: list[tuple[str, str]],
) -> str:
    """The ``v1 | v2 | v3`` label of one facet group.

    The machine-parsed count contract — agents and tests read the same
    spelling off the ``label: n`` rows and the ``other:`` tail's name
    list (gr592971), so both render through this one join."""
    return " | ".join(
        v if v is not None else _count_facet_null_label(spec)
        for v, spec in zip(vals, facets, strict=True)
    )


#: Kinds whose queryless browse takes ``sort=`` — the workflow kinds
#: whose ``PRIO:`` write spelling translates to the ``refs.prio`` column
#: (``_prio_tag.split_prio``). A ``PRIO:*`` tag *filter* matches nothing
#: on them; the empty listing names the column sort instead (gr676981).
_BROWSE_SORT_KINDS = frozenset({"gripe", "todo", "quest"})

# Browse lifecycle follows each kind's actual vocabulary; dormant quests stay live.
_BROWSE_TERMINALS: dict[str, tuple[str, ...]] = {
    "todo": ("STATUS:done", "STATUS:won't-do", "STATUS:abandoned"),
    "gripe": ("STATUS:done", "STATUS:wontfix"),
    "quest": ("STATUS:abandoned",),
    "alert": ("alert-state:resolved",),
}

#: Non-terminal STATUS values the live cohort also excludes — live but
#: parked off the open queue (gripe: ``STATUS:parked``, gr543711 — it
#: waits on ``meta.until`` and the ``gripe_parked`` cadence wakes it;
#: ``STATUS:held``, gr764123 — a friction filing parked for the triage
#: sweep's grouping lane, released by count or closed by age).
#: :func:`_live_excluded_tags` is the one set queryless browse,
#: ``status='open'`` and the hidden-count notes subtract; ``status='*'``
#: still sees everything.
_BROWSE_PARKED: dict[str, tuple[str, ...]] = {
    "gripe": ("STATUS:parked", "STATUS:held"),
}


def _live_excluded_tags(kind: str) -> list[str]:
    """Terminal + parked tag values the live cohort subtracts for ``kind``."""
    return [*_BROWSE_TERMINALS.get(kind, ()), *_BROWSE_PARKED.get(kind, ())]


def _hidden_excluded_label(kind: str, exclude_tags: list[str]) -> str | None:
    """The "N … hidden" noun for an exclusion ⊆ the live-excluded set —
    ``terminal`` when only terminals are cut, ``closed or parked`` once a
    parked status rides along. ``None`` for a caller's own ``status='!v'``
    exclusion (the terminal wording would lie there)."""
    if not exclude_tags or set(exclude_tags) > set(_live_excluded_tags(kind)):
        return None
    if set(exclude_tags) <= set(_BROWSE_TERMINALS.get(kind, ())):
        return "terminal"
    return "closed or parked"


def _tag_names_axis(t: str, axis: str) -> bool:
    """A raw ``tags=`` entry naming ``axis``, either polarity.

    ``'STATUS:open'`` pins the axis and ``'!STATUS:open'`` (gr568354)
    excludes on it — both engage the axis, so both suppress the
    implicit status default the same way a positive pin does. The
    ``!`` check strips one prefix and tolerates ``'! STATUS:x'``;
    ``parse_strict``'s whitespace guard rejects that spelling later
    anyway, so the leniency here only widens default-suppression,
    never accepts a bad tag.
    """
    s = t.strip()
    if s.startswith("!"):
        s = s[1:].lstrip()
    return s.startswith(f"{axis}:")


def _strip_status_axis(v: str) -> str:
    """Drop a redundant ``STATUS:`` axis prefix on a ``status=`` value
    (gr572709): ``status='STATUS:triaged'`` pastes the tag-axis spelling
    into the shorthand that already implies the axis — one reading, so
    strip it like the hyphen alias rather than refuse."""
    return v[7:] if v[:7].lower() == "status:" else v


def _extract_summary(body: str) -> tuple[str, int]:
    """Return ``(summary, remaining_words)`` for the list-view TOON row.

    The summary is the natural author-written first line when one
    exists (i.e. there's a ``\\n`` within budget). Failing that, the
    first sentence within ``_SUMMARY_MAX_CHARS`` of the start. Failing
    that, a hard cut + ``…``. ``remaining_words`` counts the words in
    everything past the summary so the budget signal stays honest.
    """
    if not body:
        return "", 0
    first_line, sep, rest = body.partition("\n")
    first_line = first_line.rstrip()
    if sep and len(first_line) <= _SUMMARY_MAX_CHARS:
        return first_line, len(rest.split())
    head = body[:_SUMMARY_MAX_CHARS]
    cut = -1
    for term in _SENTENCE_TERMINATORS:
        idx = head.rfind(term)
        if idx > cut:
            cut = idx
    if cut > 0:
        summary = body[: cut + 1].rstrip()
        tail = body[cut + 1 :]
    elif len(body) > _SUMMARY_MAX_CHARS:
        summary = body[:_SUMMARY_MAX_CHARS].rstrip() + "…"
        tail = body[_SUMMARY_MAX_CHARS:]
    else:
        return body.rstrip(), 0
    return summary, len(tail.split())


def scaled_age(delta: timedelta) -> str:
    """Compact one-unit age label (``43s``/``43m``/``5h``/``3d``).

    Same bucket thresholds as the web UI's relative-time formatter
    (``precis_web.timefmt._bucket``): under 90 seconds in seconds, under
    90 minutes in minutes, under 48 hours in hours, then days. A
    negative span (clock skew) clamps to ``"0s"``.
    """
    secs = max(0, int(delta.total_seconds()))
    if secs < 90:
        return f"{secs}s"
    if secs < 5400:
        return f"{secs // 60}m"
    if secs < 172800:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"


def _tag_response_body(
    *,
    sense: str,
    ref_id: int,
    added: list[Tag],
    removed_ok: list[Tag],
    removed_noop: list[Tag],
    removed_subsumed: list[Tag] | None = None,
    displaced: list[tuple[Tag, Tag]] | None = None,
) -> str:
    """Compose the ``tag()`` success message (gr192827 item 10b/10c).

    A removal used to report the same ``"tagged {sense} id=N"`` shape as
    an add — indistinguishable, and a bulk cleanup that removed nothing
    (wrong tag form) still reported blanket success. This names the verb
    that actually happened (``tagged`` / ``untagged`` / both) and calls
    out any ``remove=`` entry that was a no-op (the tag wasn't present).

    ``removed_subsumed`` (gr293293): a ``remove=`` tag on a closed axis
    that an ``add=`` tag on the *same* call already cleared. ``add_tag``
    on a closed-prefix tag deletes every existing tag in that namespace
    first (``replace_prefix`` — a ref carries at most one ``STATUS:``
    value), so by the time the matching ``remove=`` runs the row is
    already gone and ``remove_tag`` reports a false no-op. These tags
    *were* removed — just as a side effect of the add rather than the
    remove — so they count toward the ``untagged`` verb like any other
    successful removal, and get their own clause naming what actually
    happened instead of being lumped in with a tag that was never
    present at all (which would wrongly read "no such tag, unchanged"
    on a call that did apply the requested change).
    """
    removed_subsumed = removed_subsumed or []
    all_removed = removed_ok + removed_subsumed
    if added and all_removed:
        verb = "tagged/untagged"
    elif added:
        verb = "tagged"
    elif all_removed:
        verb = "untagged"
    else:
        verb = None
    body = (
        f"{verb} {sense} id={ref_id}" if verb else f"no change to {sense} id={ref_id}"
    )
    if displaced:
        # A closed-prefix add replaces the ref's previous value on that
        # axis; name it so a caller sees what the write overwrote (A7).
        body += " (replaced " + ", ".join(f"{o} -> {n}" for o, n in displaced) + ")"
    if removed_subsumed:
        subsumed_list = ", ".join(str(t) for t in removed_subsumed)
        body += f" (already cleared by the add=: {subsumed_list})"
    if removed_noop:
        noop_list = ", ".join(str(t) for t in removed_noop)
        body += f" (no such tag, unchanged: {noop_list})"
    return body


#: ``view=`` spellings agents reach for meaning "just the listing" (the
#: memory kind's ``view='index'``); the hit page is already index-shaped
#: here, so they fold to the default view (gr492994, gr492996).
_PLAIN_LISTING_VIEWS = frozenset({"index", "ids", "list"})

#: Header/join/continuation reserve (bytes) subtracted from the
#: explicit-read cap when paging a batch read: the page must leave room
#: for the batch header and the ``next:`` line it may append, so a full
#: page still passes the dispatch chokepoint whole.
_BATCH_VIEW_RESERVE_BYTES = 768


def batch_view_page_cap(max_bytes: int | None = None) -> int:
    """Page budget (bytes) for the batch ``view=``/``extent=`` read.

    Sized to the explicit-read cap, per call (gr676312): a batch id list
    is the caller naming exactly what it wants — the acknowledgement in
    Reto's 2026-11-14 direction ("if you ack it is big you should be
    able to get as much as you want") — so it pages at the same cap
    :func:`fit_result_body` applies to a single explicit read
    (:func:`precis._result_budget.explicit_read_cap`), not under the
    ~4 KiB agent-context fold the 3500-char value introduced for
    (gr515524, when any batch overflow was a context-swamp risk and the
    transport cap did not yet classify id-list reads as explicit). The
    open-ended shapes (search, list, bare single reads) keep their own
    budgets.

    ``max_bytes`` is the caller's stated bound (``args={'max_bytes':
    N}`` on the batch get), validated by the batch handler;
    the page takes it instead of the frame cap, and the ``next:``
    continuation re-states it so the cursor keeps the acknowledgement.
    It applies to the ``view=`` route only; memory refuses it on
    ``extent=`` and ``~``-selector batches, and batch extent reads page
    by ids at this same default cap. Only whole per-id blocks go on a page — a
    block is never cut mid-text — and the unread tail rides the
    ``next:`` call's id list.
    """
    base = max_bytes if max_bytes is not None else explicit_read_cap()
    return max(_BATCH_VIEW_RESERVE_BYTES * 2, base - _BATCH_VIEW_RESERVE_BYTES)


#: Gripe export target, leaving room for headers, cursors and runtime notes.
GRIPE_EXPORT_PAGE_BYTES = 20_000

#: UTF-8 byte budget for one ``view='titles'`` batch page (gr685126).
#: Under the runtime's 24,576-byte result cap with headroom for the
#: header and the ``next:`` id list, so whole entries are paged by this
#: handler rather than dropped by the cap without a continuation.
BATCH_TITLES_PAGE_BYTES = 20_000


@lru_cache(maxsize=1)
def _no_chunk_handle_read_kinds() -> frozenset[str]:
    """Kinds whose ``<code><id>`` chunk handles have no ``get(id=…)`` read.

    A chunk handle resolves through dispatch's chunk-selector path
    only when the kind's public id is a slug (``slug~ord``) or the kind
    declares ``supports_chunk_selectors`` — numeric-ref kinds (public
    id IS the ref_id) take neither, so ``gc42``/``jc7`` fall through
    with no read: those chunks show under their owning ref's views.
    Derived from ``handle_registry.CHUNK_CODES`` ∩ declared numeric
    specs (a numeric kind that later declares
    ``supports_chunk_selectors`` must be removed here — pinned by
    ``tests/test_gripe_get_hints.py``).
    """
    from precis.utils import kind_facts

    # ``all_declared_specs`` walks ``precis.handlers`` itself, so the set
    # doesn't depend on which handler modules happen to be imported in
    # this process (a bare ``NumericRefHandler.__subclasses__()`` walk
    # under-reports in tests and other hub-less contexts).
    kinds: set[str] = {
        s.kind
        for s in kind_facts.all_declared_specs()
        if s.is_numeric and s.supports_chunk_selectors is None
    }
    # Plugin ``NumericRefHandler`` subclasses (their specs live outside
    # ``precis.handlers``, so the declared-spec scan can't see them) —
    # best-effort over the subclasses imported in this process.
    stack: list[type] = [NumericRefHandler]
    while stack:
        klass = stack.pop()
        stack.extend(klass.__subclasses__())
        spec = getattr(klass, "spec", None)
        if (
            getattr(spec, "is_numeric", False)
            and getattr(spec, "supports_chunk_selectors", None) is None
        ):
            kind = getattr(klass, "kind", None)
            if kind:
                kinds.add(kind)
    out: set[str] = set()
    for k in kinds:
        try:
            handle_registry.code_for_kind(k, chunk=True)
        except KeyError:
            continue
        out.add(k)
    return frozenset(out)


def plain_listing_view(view: str | None, own_views: Any) -> str | None:
    """Fold a plain-listing ``view=`` to ``None`` unless the kind owns it."""
    if view in _PLAIN_LISTING_VIEWS and view not in own_views:
        return None
    return view


#: A keyed put's normalized ``idem_key``, bound by ``_run_idempotent``
#: for the duration of ``create()`` so a kind whose insert can record
#: the key inside its own write boundary (gripe's
#: ``file_gripe_readonly`` definer — the only insert a no-UPDATE role
#: can make, migration 0319) stamps it there instead of needing the
#: post-hoc ``update_ref`` the role would refuse (gr658432/td659660
#: review). Request-scoped like ``_PUT_PRIO``: the base ``put`` calls
#: ``_create`` with a fixed arg set, and one handler instance serves
#: concurrent calls, so nothing goes on ``self``.
_PUT_IDEM_KEY: RequestState[str | None] = RequestState("precis_put_idem_key", None)


def _export_offset(value: int | str, key: str) -> int:
    try:
        offset = int(str(value))
    except ValueError:
        offset = -1
    if not 0 <= offset <= 2**63 - 1:
        raise BadInput(
            f"args={{{key!r}: …}} must be a non-negative integer, got {value!r}",
            next="use the offset printed in the export continuation",
        )
    return offset


class NumericRefHandler(Handler):
    """Base class for numeric-id ref kinds (memory, todo, gripe, anki, …)."""

    stamps_recall = True
    #: ``get(id=N, q='…')`` is find-in-ref on every numeric-ref kind —
    #: they all carry their prose in ``chunks`` rows.
    supports_find_in_ref = True

    spec: ClassVar[KindSpec]
    kind: ClassVar[str]
    corpus_slug: ClassVar[str] = "default"
    #: The ``search`` view that renders the complete top-N handle list on
    #: this kind — the weak-match fold hint names it, so a kind that
    #: refuses ``view='ids'`` (memory accepts ``'index'``/``'count'``)
    #: points the caller at a view its search accepts (gr538076).
    search_ids_view: ClassVar[str] = "ids"
    #: ``get``/``tag``/``link`` accept ``id=[...]`` (one call, many refs). Opt-in per
    #: kind; the base ``_coerce_id`` refuses a list everywhere else with a
    #: ``BadInput`` that names this form, so the one shape agents try after
    #: a long singleton loop degrades instead of crashing.
    batch_ids: ClassVar[bool] = False
    #: Opt into tag batches independently of the other verbs.
    tag_batch_ids: ClassVar[bool] = False

    #: ``link`` takes ``meta=``/``reason=`` (edge meta, gr662070). Kinds
    #: with their own ``link`` override (memory/todo/...) handle it there;
    #: this flag opens the base ``link`` path, refused everywhere else.
    link_meta: ClassVar[bool] = False

    #: Tags applied automatically on `put`-create. e.g. for todo:
    #: ``("STATUS:open",)`` so every new todo starts open.
    default_tags_on_create: ClassVar[tuple[str, ...]] = ()

    #: Singular noun used in user-facing messages ("memory id=…",
    #: "todo id=…", …). Defaults to the kind name.
    sense: ClassVar[str] = ""

    #: When True, put-create emits a synthetic ``card_combined`` chunk
    #: (``ord=-1``) holding the ref's text so the embed worker
    #: vectorizes it and semantic search finds neighbours. Scoped to
    #: ``memory`` for the dreaming capability (see
    #: gr690614); widen to other note-like kinds later.
    emits_card: ClassVar[bool] = False

    #: Create-time hooks (default: identity / empty). A subclass that stores
    #: structured state alongside the body — e.g. ``anki`` keeps the Anki note
    #: shape (notetype/deck/fields) in ``meta`` and embeds a markup-stripped
    #: card — overrides these instead of reimplementing the atomic ``_create``
    #: transaction (tags + link + card all land together or roll back).
    def _initial_meta(self, text: str, tags: list[str]) -> dict[str, Any]:
        """Meta JSON stamped on the ref at put-create. Default: empty. ``tags``
        is the full create-time tag set (defaults + caller's) so a subclass can
        derive meta from a tag — e.g. ``anki`` reads a ``deck-<topic>`` tag."""
        return {}

    def _card_combined_text(self, text: str) -> str:
        """Text embedded into the ``card_combined`` search chunk. Default:
        the body verbatim. ``anki`` strips ``{{cN::…}}`` cloze markup here."""
        return text

    #: Opt-in: forward a ``put(meta=...)`` dict into create for validation
    #: and merging by the kind.
    accepts_put_meta: ClassVar[bool] = False

    def _merge_put_meta(
        self, text: str, meta: dict[str, Any], put_meta: dict[str, Any]
    ) -> dict[str, Any]:
        """Fold the caller's ``put(meta=)`` into ``_initial_meta``'s result
        (validating it). Only called when ``accepts_put_meta`` and non-empty."""
        return meta

    def _card_text_for(self, text: str, meta: dict[str, Any]) -> str:
        """``card_combined`` text given the final create-time meta. Default
        ignores meta (``_card_combined_text``); ``taxon`` folds aliases in."""
        return self._card_combined_text(text)

    def _ref_title(self, text: str) -> str:
        """``refs.title`` at create. Default: the body verbatim."""
        return text

    #: When True, put-create (and the subclass's ``edit``) resolves every
    #: ``kind:ref`` handle in the body and materialises ``related-to``
    #: links to those refs — so the note becomes a graph node reachable
    #: from its targets, not just visually at read time. Scoped to
    #: ``memory`` for now. Links carry ``meta={'auto': 'mention'}`` so
    #: an edit can re-sync them without touching hand-curated links.
    autolink_mentions: ClassVar[bool] = False

    #: When True, create/edit acks reinforce first-line discipline: a
    #: filler-looking first line ("Notes on…", "Re:") gets a one-line
    #: nudge toward the precis-firstline-help skill. The convention lands
    #: at the point of writing, no pre-fetch required. Scoped to memory.
    firstline_discipline: ClassVar[bool] = False

    #: When True, ``search`` / ``search_hits`` query the ref's body (and
    #: comment) *chunks* grouped by ref, instead of matching ``ref.title``
    #: only. Kinds whose prose lives in chunks (memory's ``memory_body``,
    #: gripe's body + comment timeline) opt in; kinds whose title *is* the
    #: content keep the default title-only search. The shared machinery
    #: lives in :meth:`_search_body_chunks` / :meth:`_body_search_hits`.
    search_body_chunks: ClassVar[bool] = False

    #: ``id='/<view>'`` list views whose ``_list_view`` takes ``page=`` and
    #: windows its rows. ``get(id='/<view>', page=N)`` on any other view is
    #: refused rather than re-showing page 1 (gr497175).
    paged_list_views: ClassVar[frozenset[str]] = frozenset()

    #: Synthetic card kinds (``ord < 0``) the title+block hybrid search also
    #: scans. Default ``None`` = body chunks only. A kind whose searchable
    #: text lives only in its card (``taxon``: ``('card_combined',)``) opts in
    #: so its definition is lexically findable with the embedder down.
    search_card_kinds: ClassVar[tuple[str, ...] | None] = None

    #: When body-chunk search surfaces hits, heat their salience-bearing
    #: chunks (dreaming recall reinforcement). Memory opts in; gripe stays
    #: out so bug reports never enter the dream frontier.
    heat_salience_on_body_search: ClassVar[bool] = False

    #: Opt the rendered body-chunk search into :meth:`_rerank_fused` over
    #: the fused pool (memory: gr548265). Off = the store's RRF order.
    fused_rerank: ClassVar[bool] = False

    #: Per-kind default for the ``search(status=…)`` shorthand. When set
    #: (e.g. gripe → ``'open'``), a bare ``search(kind=K, …)`` filters by
    #: ``STATUS:<value>`` — the everyday "what's still open?" call — unless
    #: the caller passes an explicit ``status=``, already pins a ``STATUS:``
    #: tag, or opts out with ``status='*'``. ``None`` (the default) means no
    #: implicit status filter, matching the historical behaviour for every
    #: kind that doesn't set it.
    default_search_status: ClassVar[str | None] = None

    #: ``status=`` spellings that mean "the live cohort" — every
    #: non-terminal STATUS — rather than the literal value. Gripe's
    #: ``'open'`` is the everyday "what's still open?" spelling, but the
    #: literal ``STATUS:open`` cohort emptied once triage moved filings
    #: to ``triaged``/``ready_for_fix`` (gr530682: ``/open`` reported an
    #: empty tracker while ~175 live gripes sat at later statuses).
    #: Resolved to the :data:`_BROWSE_TERMINALS` exclusion — the same
    #: channel ``status='!v'`` rides — so the lifecycle's status list
    #: stays the single source (adding a non-terminal STATUS value needs
    #: no change here). The literal value stays reachable via an
    #: explicit ``tags=['STATUS:open']`` pin.
    live_status_spellings: ClassVar[frozenset[str]] = frozenset()

    #: ``status=`` spellings that map onto a canonical STATUS value
    #: before vocabulary validation (gripe: the closing comment
    #: convention is ``resolved: <sha>``, so agents reach for
    #: ``status='resolved'`` — gr592737). Applied in
    #: :meth:`_apply_status_default` on both the positive and the
    #: ``status='!v'`` negation paths; ``tag()``/``put()`` writes are
    #: untouched — an alias is a *read* shorthand, not a stored value.
    status_aliases: ClassVar[dict[str, str]] = {}

    #: Kind-owned ``view=`` spellings the unknown-view refusal lists after
    #: the shared ``count``/``meta``/``tags`` (job: ``parked``).
    extra_search_views: ClassVar[tuple[str, ...]] = ()

    #: Queryless browse order when the caller passes no ``sort=``
    #: (``'recency'`` or ``'prio'``). Gripe browses by priority.
    browse_default_sort: ClassVar[str] = "recency"

    #: ``search(view='full'|'body')`` with no ``q=`` reads the whole filtered
    #: cohort through the batch packer (gr676097); opt-in per kind.
    cohort_read: ClassVar[bool] = False

    #: :meth:`Store.list_refs` ``order_by`` key behind ``sort='prio'``.
    #: The default breaks PRIO ties newest-update first; gripe uses
    #: ``'prio_age'`` (oldest first within a PRIO).
    prio_order_by: ClassVar[str] = "prio_asc"

    #: Tag value prefixes a *list row's* tags cell keeps — the hits
    #: table, ``view='list'`` and ranked-hit chips all read it. ``None``
    #: keeps every chip. Gripe caps to ``cluster:`` — the one tag a
    #: 100-row listing still groups by; the rest are bytes the reader
    #: already has (gr572710). The eye header is not a row surface: it
    #: renders the full set.
    list_row_tag_prefixes: ClassVar[tuple[str, ...] | None] = None
    #: Omit these columns only when every cell on the page is empty or zero.
    list_drop_constant_cols: ClassVar[tuple[str, ...]] = ()

    #: Open-tag axis (``'cluster'`` → ``cluster:*``) a queryless list that
    #: overflows its page summarises under the header — group counts over
    #: the whole filtered set plus a pasteable narrowing call
    #: (:meth:`_facet_line`). ``None`` = no line. Kinds whose natural
    #: grouping lives in ``meta`` rather than a tag (job's ``job_type``)
    #: set :attr:`facet_meta_key`, kinds whose grouping is a closed tag
    #: namespace (quest's ``STATUS:``) set :attr:`facet_closed_axis`;
    #: the three are mutually exclusive.
    facet_axis: ClassVar[str | None] = None

    #: ``meta`` key a queryless overflowing list groups by instead of an
    #: open-tag axis (:attr:`facet_axis`) — the facet line counts
    #: ``meta ->> key`` values and its narrowing call rides
    #: ``args={key: <value>}`` (gr639965: job's ``job_type`` never appears
    #: as a tag, so a tag axis can't name its groups). ``None`` = the
    #: meta axis is not used.
    facet_meta_key: ClassVar[str | None] = None

    #: Closed-namespace tag axis (``'STATUS'`` → groups ``STATUS:active``
    #: …) a queryless overflowing list groups by — the
    #: :attr:`facet_axis` shape for kinds whose natural grouping lives in
    #: a closed tag namespace rather than open ``prefix:*`` tags or meta
    #: (gr639965: quest's lifecycle is the grouping every quest carries).
    #: The store renders the group labels canonically, so the narrowing
    #: door stays a ``tags=[…]`` paste like the open axis. ``None`` = not
    #: used; mutually exclusive with the other two facet knobs.
    facet_closed_axis: ClassVar[str | None] = None

    #: The single-id view that reads one ref completely — named on the
    #: batch footer's read-one hint (gr572710: gripe's bare get is the
    #: card + body, not the comments, so its hint names ``view='full'``).
    #: ``None`` means the bare get already is the complete read.
    complete_get_view: ClassVar[str | None] = None

    def __init__(self, *, hub: Hub) -> None:
        if hub.store is None:
            raise InitError(f"{self.kind}: store required")
        self.store = hub.store
        # Stash the hub so ad-hoc-constructed handlers (e.g.
        # ``JobHandler(hub=hub)`` minted inside another handler, never
        # ``_register_with``-ed) can still reach hub services — the job
        # parent-kind check consults registered specs for can_own_jobs.
        self.hub = hub

    # Convenience: callers / tests sometimes use `handler.sense` to
    # build messages — keep it cheap.
    @classmethod
    def _sense(cls) -> str:
        return cls.sense or cls.kind

    # ── ref resolution with soft-delete distinction ────────────────

    def _resolve_live_ref(self, ref_id: int) -> Ref:
        """Fetch a ref by id, raising ``Gone`` if soft-deleted and
        ``NotFound`` if it never existed.

        MCP critic MINOR-C (round 1): before this split, both cases
        returned the same ``[error:NotFound]`` envelope, so the LLM
        couldn't tell whether it hit a typo (try a different id) or
        a tombstone (the row was deleted, no MCP undo). Distinct
        envelopes mean the recovery vocabulary is sharp.

        The ``Gone`` path uses ``include_deleted=True`` on
        ``get_ref`` so soft-deleted rows surface for detection;
        they're still excluded from every other read path.
        """
        ref = self.store.get_ref(kind=self.kind, id=ref_id)
        if ref is not None:
            return ref
        # Second probe: does the row exist but is soft-deleted?
        tombstone = self.store.get_ref(kind=self.kind, id=ref_id, include_deleted=True)
        if tombstone is not None:
            # Point at what's actionable, not only at the SQL-layer
            # post-mortem: agents kept retrying the same get() when the
            # answer was "no MCP undo" (gr503546). The gardening idiom
            # leaves a trail — ``meta.superseded_by``, an inbound
            # ``supersedes`` edge, or the delete's ``reason=`` naming the
            # survivor — so follow it before falling back to a search on
            # the tombstone's title.
            sql_note = (
                "post-mortem only - soft-deleted refs are "
                "recoverable at the SQL layer by setting "
                "retired_at=NULL on the row"
            )
            successor = self._successor_ref(tombstone)
            if successor is not None:
                sid, skind = successor
                handle = handle_registry.try_format(skind, sid) or f"{skind}:{sid}"
                raise Gone(
                    f"{self._sense()} id={ref_id} was soft-deleted "
                    f"(superseded by {handle}; row retained for audit, "
                    "no MCP undo)",
                    next=f"{render_verb('get', skind, id=sid)}\n{sql_note}",
                )
            words = " ".join((tombstone.title or "").split()[:6]) or "..."
            space = next(
                (
                    f"{t.prefix}:{t.value}" if t.prefix else t.value
                    for t in self.store.tags_for(ref_id)
                    if (t.prefix or "").upper() == "SPACE"
                    or t.value.upper().startswith("SPACE:")
                ),
                None,
            )
            raise Gone(
                f"{self._sense()} id={ref_id} was soft-deleted "
                "(row retained for audit; no MCP undo)",
                next=(
                    f"{
                        render_verb(
                            'search',
                            self.kind,
                            q=words,
                            tags=[space] if space else None,
                        )
                    }\n{sql_note}"
                    if self.spec.supports_search
                    else sql_note
                ),
            )
        # Third probe, in the shared miss classifier (gr593339): the
        # id space is global across kinds, so the miss may be a
        # foreign id (another kind's ref, live or tombstoned) rather
        # than a missing row — a bare "not found" there has the
        # caller repeat the identical call. The helper names the
        # real kind; a truly-absent id gets the list/search doors.
        raise_ref_miss(
            self.store,
            kind=self.kind,
            ref_id=ref_id,
            sense=self._sense(),
            list_view=("recent" if "recent" in self._supported_list_views() else None),
            searchable=self.spec.supports_search,
        )

    def _live_kind_of(self, ref_id: int) -> str | None:
        """The kind of a live ref, or ``None`` when it is gone/missing."""
        found = self.store.fetch_refs_by_ids([ref_id])
        ref = found.get(ref_id)
        return ref.kind if ref is not None else None

    def _successor_ref(self, tombstone: Ref) -> tuple[int, str] | None:
        """The live ref a tombstone points at as its replacement, if any.

        Three breadcrumbs, in the order a gardening session leaves them
        (gr503546): ``meta.superseded_by`` chains (dedup merge, memory
        ``supersede``, the thread sweep's stamp), then the newest
        ``ref_events`` row's ``reason`` naming a handle
        (``delete(reason='merged into meNNN')``), then an inbound
        ``supersedes`` edge — the link-new-to-old-then-delete idiom.
        Every candidate must resolve to a *live* ref before it is named.
        """
        tid = tombstone.id
        if (sid := self.store.follow_supersede(tid)) is not None:
            if (k := self._live_kind_of(sid)) is not None:
                return sid, k
        for ev in self.store.events_for(tid, limit=3):
            cand = self._reason_named_ref(ev.payload)
            if cand is None:
                continue
            if (k := self._live_kind_of(cand)) is not None:
                return cand, k
            # The named node may itself be retired — follow its own trail.
            if (sid := self.store.follow_supersede(cand)) is not None and (
                k := self._live_kind_of(sid)
            ) is not None:
                return sid, k
        seen = {tid}
        frontier = [tid]
        for _ in range(4):
            nxt: list[int] = []
            for fid in frontier:
                for link in self.store.links_for(
                    fid, direction="in", relation="supersedes"
                ):
                    src = link.src_ref_id
                    if src in seen:
                        continue
                    seen.add(src)
                    if (k := self._live_kind_of(src)) is not None:
                        return src, k
                    nxt.append(src)
            if not nxt:
                return None
            frontier = nxt
        return None

    @staticmethod
    def _reason_named_ref(payload: dict[str, Any]) -> int | None:
        """First refs-backed handle in an event payload's ``reason``/text."""
        reason = payload.get("reason") if isinstance(payload, dict) else None
        if not isinstance(reason, str):
            return None
        for tok in _HANDLE_TOKEN.findall(reason):
            parsed = handle_registry.parse(tok)
            if parsed is not None and not parsed[1]:
                return parsed[2]
        return None

    # ── get ─────────────────────────────────────────────────────────

    def eye_focus(self, *, id: Any) -> EyeFocus:
        """The eye's focus on one ref, resolved the way this kind's ``get``
        resolves it — ``kind:id`` link targets, pub-id slugs where the
        subclass overrides ``_coerce_id``, and ``Gone`` for a soft-deleted
        row — before the shared render (:mod:`precis.handlers._eye`). The
        single eye and each id of a batch eye (one combined render,
        gr659493) both resolve here.

        Chunk handles can arrive raw or as ``<id>~<ord>``. Resolve the
        owner first so its live-ref checks still apply, then focus the chunk;
        a missing chunk or a kind without chunk handles falls back to its ref.
        This kind's record handle (``gr12``) resolves too: dispatch rewrites
        a scalar one, but not the elements of a batch eye's list.
        """
        id = self._own_record_pk(id)
        parsed = handle_registry.parse(id) if isinstance(id, str) else None
        if parsed is not None and parsed[0] == self.kind and parsed[1]:
            resolved = self.store.resolve_handle(id)
            if resolved is not None:
                self._resolve_live_ref(resolved.ref_id)
            return super().eye_focus(id=id)
        if isinstance(id, str) and "~" in id:
            base, _, selector = id.partition("~")
            ref = self._resolve_live_ref(self._coerce_id(base))
            if handle_registry.try_format(self.kind, 0, chunk=True) is not None:
                try:
                    return super().eye_focus(id=f"{ref.id}~{selector}")
                except NotFound:
                    pass
            return super().eye_focus(id=int(ref.id))
        ref = self._resolve_live_ref(self._coerce_id(id))
        return super().eye_focus(id=int(ref.id))

    @classmethod
    def _own_record_pk(cls, id: Any) -> Any:
        """``id`` as this kind's integer pk when it is one of this kind's
        record handles (``gr12`` → 12), else unchanged."""
        if isinstance(id, str):
            parsed = handle_registry.parse(id.strip())
            if parsed is not None and parsed[0] == cls.kind and not parsed[1]:
                return parsed[2]
        return id

    def find_in_ref(
        self,
        *,
        id: Any = None,
        q: Any = None,
        view: Any = None,
        context: Any = None,
    ) -> Response:
        """``get(id=N, q='…')`` — matching passages inside one ref (gr486840).

        Resolves the id the way ``get`` does (int / ``<kind>:<int>`` /
        universal handle, ``Gone`` on tombstones), then scans every
        non-synthetic chunk — body *and* comments — via the shared
        find-in-ref renderer. The dispatcher routes ``q`` here before
        ``get``; the early route inside ``get`` covers direct calls.
        """
        from precis.handlers._find_in_ref import find_preflight, find_response

        find_preflight(kind=self.kind, id=id, view=view, q=q)
        ref = self._find_resolve_ref(id)
        chunks = self.store.chunks.list_chunks_for_ref(ref.id)
        display = handle_registry.try_format(self.kind, ref.id) or str(ref.id)
        resp = find_response(
            kind=self.kind,
            display=display,
            chunks=chunks,
            q=str(q).strip(),
            context=context,
            ref_id=ref.id,
        )
        return self._frame_response(ref, resp)

    def _find_resolve_ref(self, id: Any) -> Ref:
        """``id`` → live ref for :meth:`find_in_ref` — ``_coerce_id`` +
        ``_resolve_live_ref`` by default; kinds whose public id isn't the
        bare int (finding's pub_id, llm's model slug, fleet's
        ``vendor:host:project:tree`` key, taxon's path) override so the
        find addresses refs the same way ``get`` does."""
        return self._resolve_live_ref(self._coerce_id(id))

    def _route_find(self, *, id: Any, view: Any, q: Any) -> Response | None:
        """First-line ``get`` guard for direct calls (gr486840).

        Returns the find-in-ref response when ``q`` is set on a
        non-eye-view get, ``None`` otherwise — subclasses that intercept
        their own ``view=`` before ``super().get`` call this first so a
        ``view=<custom>``+``q`` call can't drop the find silently.
        """
        if q is not None and not is_eye_view(view):
            return self.find_in_ref(id=id, view=view, q=q)
        return None

    def get(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        view: str | None = None,
        q: str | None = None,
        of_kind: str | None = None,
        # ``view='links'``'s relation filter (``args={'rel': 'touched'}``)
        # — narrows the link table to one relation, the same narrowing
        # ``of_kind`` gives on the endpoint kind (gr514335: a hot ref's
        # unfiltered links view runs to hundreds of KB).
        rel: str | None = None,
        # ``view='links'``'s direction filter (``args={'direction':
        # 'out'}``) — 'out' keeps only this ref's outbound edges, 'in'
        # only inbound; 'both'/omitted keeps both sections (gr631571).
        direction: str | None = None,
        # ``view='diff'``'s sha, arriving through ``get``'s ``args=``
        # extras channel (``args={'since': <sha>}`` — the sha a review's
        # ``content_sha`` carries, or any ``prev_sha``/``new_sha`` in the
        # ref's ``view='history'`` chain). Named like finding's
        # payload/loser/page rather than swallowed by ``**_kw``:
        # ``_accepted_kwargs`` excludes VAR_KEYWORD catch-alls, so an
        # undeclared extras key would be rejected as a typo upstream.
        since: str | int | None = None,
        # ``args={'closed_since'/'closed_until': ISO}`` on a paged
        # closure list view (gripe's ``/done``): bound the STATUS-tag
        # set-time the view orders by (gr592737). Named like
        # ``search``'s closure args — ``since`` is already claimed by
        # ``view='diff'``'s sha on this verb.
        closed_since: str | None = None,
        closed_until: str | None = None,
        # ``view='raw'``'s single-key door (gr635381):
        # ``args={'meta_key': '<key>'}`` renders just that meta value in
        # full — the follow-up the elision line prints when a top-level
        # meta value outgrows :data:`_RAW_META_ELIDE_CHARS`.
        meta_key: str | None = None,
        # ``view='dependants'``'s walk args (gr626866):
        # ``args={'depth'|'limit'|'cursor'}`` — named like the other
        # view extras so the args-gate doesn't typo-refuse them.
        depth: int | str | None = None,
        limit: int | str | None = None,
        cursor: str | None = None,
        reason: str | None = None,
        relation: str | None = None,
        src_kind: str | None = None,
        dst_kind: str | None = None,
        include_structural: bool | None = None,
        count: bool | None = None,
        space: str | None = None,
        under: str | int | None = None,
        endpoint: str | None = None,
        tag_prefixes: Any = ...,
        # ``view='log'``'s event drilldown (gr821012):
        # ``args={'event_id': N, 'payload_offset': M}`` — a character
        # window into the stored JSON so a long retag reason stays
        # recoverable. ``payload_offset`` deliberately isn't the plain
        # ``offset`` key: gripe's ``/holds`` walk and quest's
        # ArgsSpec already claim that name for row paging.
        event_id: int | str | None = None,
        payload_offset: int | str | None = None,
        # ``args={'max_bytes': N}`` — the caller's stated read bound on a
        # batch of ids (gr676312): pages the per-id view blocks at the
        # stated size instead of the explicit-read cap, and rides the
        # ``next:`` continuation. Declared (not swallowed by ``**_kw``)
        # so the args= extras gate passes it; the dispatch chokepoint
        # reads the same value for the fitted-body cap.
        max_bytes: int | str | None = None,
        **_kw: Any,
    ) -> Response:
        if (event_id is not None or payload_offset is not None) and (
            view != "log"
            or id is None
            or isinstance(id, list)
            or (isinstance(id, str) and id.startswith("/"))
            or q is not None
            or event_id is None
        ):
            raise BadInput(
                "event_id= and its payload_offset= require a single-ref log read",
                next=f"{render_verb('get', self.kind, id='<ref>', view='log')}",
            )
        missing_queue = id == "/links" or (view == "links" and reason == "missing")
        if reason is not None and (reason != "missing" or not missing_queue):
            raise BadInput(
                "reason='missing' requires view='links' or id='/links'",
                next=f"{render_verb('get', self.kind, id=id, view='links', reason='missing')}",
            )
        if missing_queue:
            if q is not None or of_kind is not None:
                raise BadInput(
                    "missing reasons take src_kind/dst_kind, not q/of_kind",
                    next='get {"path": "memory/get", "id": "/links", "src_kind": "memory"}',
                )
            if id == "/links":
                self._check_list_id_view(id, view)
            from precis.handlers._links_missing_reason import render_missing_reasons

            focus = (
                None
                if id == "/links"
                else self._resolve_live_ref(self._coerce_id(id)).id
            )
            return render_missing_reasons(
                self.store,
                kind=self.kind,
                id_arg=str(id),
                focus_ref_id=focus,
                relation=relation or rel,
                src_kind=src_kind,
                dst_kind=dst_kind,
                include_structural=include_structural,
                count=count,
                space=space,
                under=under,
                endpoint=endpoint,
                direction=direction,
                cursor=cursor,
                limit=limit,
            )
        if (closed_since is not None or closed_until is not None) and not (
            isinstance(id, str) and id.startswith("/")
        ):
            raise BadInput(
                "args={'closed_since'/'closed_until'} bound a closure list "
                "view (id='/<view>') — a single-ref read has no closure "
                "window to filter",
                next=f"{render_verb('get', self.kind, id='/done', closed_since='<ISO>', closed_until='<ISO>')}",
            )
        # find-in-ref (gr486840): ``q`` on a concrete get is the shared
        # find, never silently dropped. Eye views keep their own ``q``
        # (ring expansion); the ladder routes through ``eye`` below.
        if (r := self._route_find(id=id, view=view, q=q)) is not None:
            return r
        if meta_key is not None and (view != "raw" or isinstance(id, list)):
            raise BadInput(
                '"meta_key": "<key>" selects one meta key inside a '
                f"single-ref view='raw', not id={id!r} view={view!r}",
                next=(
                    f"{render_verb('get', self.kind, id='<id>', view='raw', meta_key=meta_key)}"
                ),
            )
        if (depth is not None or limit is not None or cursor is not None) and (
            view != "dependants" or isinstance(id, list)
        ):
            raise BadInput(
                "args={'depth'|'limit'|'cursor'} bound a single-ref "
                f"view='dependants' walk, not id={id!r} view={view!r}",
                next=(
                    f"{render_verb('get', self.kind, id='<id>', view='dependants', depth=2, limit=25)}"
                ),
            )
        if isinstance(id, list):
            return self._get_batch(
                id, view=view, tag_prefixes=tag_prefixes, max_bytes=max_bytes
            )
        # `id='/recent'` and similar path views — subclasses may
        # implement custom list shapes (e.g. todo's open / done filters).
        if isinstance(id, str) and id.startswith("/"):
            self._check_list_id_view(id, view)
            list_resp = self._list_view_paged(
                id[1:],
                _kw.get("page"),
                _kw.get("page_size"),
                _kw.get("sort"),
                closed_since=closed_since,
                closed_until=closed_until,
            )
            if list_resp is not None:
                return list_resp
            # Enumerate the actual list views this handler supports
            # rather than pointing at a per-kind help skill that may
            # not exist (e.g. a ``precis-<kind>-help`` for a kind that
            # never got one). The MCP critic flagged the dangling
            # reference as MINOR #5: a caller who follows a
            # "see precis-<kind>-help" hint dead-ends because the skill
            # file was never written.
            # Always spell the supported views inline so the agent has
            # a working recovery path. (Critic MINOR #5.)
            views = self._supported_list_views()
            view_list = ", ".join(f"/{v}" for v in views) if views else "(none)"
            raise Unsupported(
                f"unknown list view {id!r} for kind={self.kind!r}",
                options=list(views),
                next=f"list views available for {self.kind!r}: {view_list}",
            )
        if id is None and view is None:
            # Bare get → list recent, if subclass supports it.
            list_resp = self._list_view("recent")
            if list_resp is not None:
                return list_resp
            raise BadInput(
                f"{self._sense()} get requires id=",
                next=f"{render_verb('get', self.kind, id='<int>')}",
            )

        if id is None and view is not None and view in self._search_view_names():
            # A search-side view (e.g. todo's 'projects'/'doable') passed to
            # get() with no id — without this the caller hits the generic
            # "requires id=" and can't tell the view name was fine, just on
            # the wrong verb. Redirect to search explicitly (gr48523).
            raise BadInput(
                f"{view!r} is a search view for kind={self.kind!r}, not a get view",
                next=f"{render_verb('search', self.kind, view=view)}",
            )

        if is_eye_view(view):
            # The eye ladder on a direct handler call; the MCP door reaches
            # ``eye`` through the dispatcher before ``get`` runs.
            return self.eye(id=id, extent=view, q=q)
        ref_id = self._coerce_id(id)
        if view == "retired":
            # Opt-in tombstone read (gr548660): the only get that does
            # not redirect to the survivor — it renders the retired row
            # itself, so resolution must see soft-deleted rows.
            ref = self.store.get_ref(kind=self.kind, id=ref_id, include_deleted=True)
            if ref is None:
                raise NotFound(
                    f"{self._sense()} id={ref_id} not found",
                    next=(
                        f"{render_verb('search', self.kind, q='...')} to find existing"
                        if self.spec.supports_search
                        else None
                    ),
                )
            from precis.handlers._retired_view import render_retired_ref

            return render_retired_ref(self.store, ref)
        ref = self._resolve_live_ref(ref_id)
        if view is not None:
            if view == "titles":
                # A batch-only read (gr685126). A single get already
                # renders the full title, and folding to the whole render
                # would bury the caller's ask — name the batch shape.
                raise Unsupported(
                    f"view='titles' reads many {self._sense()} at once, "
                    f"not one (id={ref.id})",
                    next=f"{render_verb('get', self.kind, id=[ref.id], view='titles')}",
                )
            if view not in _BASE_VIEWS:
                # gr613469: lead with the corrected call — the caller's
                # own get (q=/rel=/every arg preserved, review td680653)
                # with the nearest valid view swapped in — ahead of the
                # vocabulary.
                near = nearest_option(view, _BASE_VIEWS)
                corrected = (
                    retry_call("get", kind=self.kind, id=ref.id, view=near)
                    if near
                    else None
                )
                nexts = [corrected] if corrected else []
                nexts.append(
                    f"views available for {self.kind!r}: {', '.join(_BASE_VIEWS)}"
                )
                raise Unsupported(
                    f"unknown view {view!r} for kind={self.kind!r}",
                    options=list(_BASE_VIEWS),
                    next=nexts,
                )
            if view == "dependants":
                from precis.handlers._dependants_view import (
                    render_dependants_view,
                )

                walk_args: dict[str, Any] = {}
                if depth is not None:
                    walk_args["depth"] = depth
                if limit is not None:
                    walk_args["limit"] = limit
                if cursor is not None:
                    walk_args["cursor"] = cursor
                resp = render_dependants_view(
                    self.store,
                    kind=self.kind,
                    sense=self._sense(),
                    ref_id=ref.id,
                    id_arg=str(ref.id),
                    args=walk_args,
                )
            elif view == "links":
                if rel is not None:
                    rel = validate_relation(str(rel), store=self.store)
                if direction is not None and direction not in ("out", "in", "both"):
                    raise BadInput(
                        f"direction= must be 'out', 'in' or 'both', got {direction!r}",
                        options=["out", "in", "both"],
                        next=(
                            f"{render_verb('get', self.kind, id=ref.id, view='links', direction='out')}"
                        ),
                    )
                resp = self._render_links_view(
                    ref, of_kind=of_kind, rel=rel, direction=direction
                )
            elif view == "log":
                from precis.handlers._event_log_render import (
                    log_integer,
                    render_event_log,
                )

                # Per-kind source filter: chase-driven kinds (finding)
                # narrow to source='chase' so the log is the chase
                # decision trail rather than every event ever logged
                # against the ref. Subclasses override
                # ``_event_log_source()`` to customise.
                resp = render_event_log(
                    self.store,
                    ref.id,
                    source=self._event_log_source(),
                    kind=self.kind,
                    event_id=None
                    if event_id is None
                    else log_integer(
                        event_id, "event_id", ref.id, minimum=1, kind=self.kind
                    ),
                    offset=0
                    if payload_offset is None
                    else log_integer(
                        payload_offset,
                        "payload_offset",
                        ref.id,
                        minimum=0,
                        kind=self.kind,
                    ),
                )
            elif view == "raw":
                resp = Response(
                    body=self._render_raw(
                        ref, self.store.tags_for(ref.id), meta_key=meta_key
                    ),
                    result_count=1,
                )
            elif view == "history":
                from precis.handlers._revision_view import render_revision_history

                resp = render_revision_history(self.store, ref)
            elif view == "diff":
                from precis.handlers._revision_view import render_revision_diff

                resp = render_revision_diff(self.store, ref, since)
            elif view == "meta":
                resp = Response(body=self._render_meta_view(ref), result_count=1)
            elif view == "tags":
                resp = Response(body=self._render_tags_view(ref), result_count=1)
            else:
                resp = self._render_default_get(ref)
        else:
            resp = self._render_default_get(ref)
        return self._frame_response(ref, resp)

    def _frame_response(self, ref: Ref, resp: Response) -> Response:
        """Wrap a resolved single-ref read in its gr739333 record frame.

        The frame is idempotent — a renderer that already framed its own
        body (the tombstone ``view='retired'``, which carries the
        re-point target the base frame can't see) passes through
        unchanged, so every single-ref view gets exactly one pair.
        """
        if resp.body.startswith("<record "):
            return resp
        return dataclasses.replace(
            resp, body=record_frame.frame_record(self.store, ref, resp.body)
        )

    def _render_default_get(self, ref: Ref) -> Response:
        """Render the bare and ``full`` reads after shared selector validation.

        Alias and profile override this hook to preserve their usual payloads.
        """
        tags = self.store.tags_for(ref.id)
        body = self._render_one(ref, tags)
        # F8: surface the link graph for this ref so the agent's
        # recall step actually sees connections the write step made.
        # gr311344: capped the same way paper.py's overview append is
        # (DEFAULT_LINK_ROW_CAP, priority=True) — an unbounded links
        # section on a heavily-linked numeric ref (a long-lived
        # quest/gripe can accumulate thousands of links) rendered every
        # row on the request thread, hanging a bare get(). priority=True
        # surfaces evidential relations (contradicts/supports/…) ahead of
        # the catch-all related-to flood; the overflow line still points
        # at view='links' for the full graph. gr311679: the cap moved to
        # a named module constant (shared with paper.py's identical
        # callsite) instead of a bare literal, so the two never drift.
        from precis.handlers._links_render import DEFAULT_LINK_ROW_CAP

        body += self._render_links_section(
            ref, limit=DEFAULT_LINK_ROW_CAP, priority=True
        )
        body += self._render_one_footer(ref, tags)
        return Response(body=body, result_count=1)

    def _render_one_footer(self, ref: Ref, tags: list[Tag]) -> str:
        """Kind-specific footer after the links on a default single-ref read."""
        return ""

    def _event_log_source(self) -> str | None:
        """Subsystem to filter ``view='log'`` to, or ``None`` for all.

        Default: no filter (show every event). Subclasses with a
        natural per-subsystem identity override (e.g. ``FindingHandler``
        returns ``'chase'``).
        """
        return None

    # ── search ─────────────────────────────────────────────────────

    def _parse_tag_prefixes(self, value: Any = ...) -> tuple[str, ...] | None:
        """Resolve the optional open-tag row selection once per request."""
        if value is ...:
            return self.list_row_tag_prefixes
        if not isinstance(value, str) or not value.strip():
            raise BadInput(
                "tag_prefixes must be a non-empty comma-separated string",
                next='use "tag_prefixes": "thread,fix,reto"',
            )
        parts = [part.strip().removesuffix(":") for part in value.split(",")]
        if not all(parts):
            raise BadInput(
                "tag_prefixes must name non-empty prefixes",
                next='use "tag_prefixes": "thread,fix,reto"',
            )
        return tuple(dict.fromkeys(part + ":" for part in parts))

    def search(
        self,
        *,
        q: str | None = None,
        status: str | None = None,
        tags: list[str] | None = None,
        link: str | None = None,
        page_size: int = 10,
        page: int = 1,
        mode: str | None = None,
        sort: str | None = None,
        # ``view='count'`` (gr472990): the filtered total + facet counts
        # instead of a hit page — ``group_by=`` picks the facets
        # ('state', 'meta.<key>', 'tag:<axis>'; comma-separated or list).
        # ``since=`` (inclusive) and ``until=`` (exclusive) bound
        # refs.created_at on counts and queryless listings. Dispatch routes
        # dated ranked searches to the source-search primitive upstream.
        view: str | None = None,
        group_by: str | list[str] | None = None,
        agg: str | None = None,
        # ``str`` parses via ``_parse_window_bound`` (ISO or a span like
        # ``30m``); kinds that resolve their own bound spellings (job's
        # hours/days age, gr536316) pass the already-parsed datetime
        # through.
        since: str | datetime | None = None,
        until: str | datetime | None = None,
        # ``args={'closed_since'/'closed_until': ISO}`` — bound the
        # *closure* clock, not mint time: the set-time of the ref's
        # newest live terminal ``STATUS`` tag (gr592737). A queryless
        # listing orders newest-closed first; ``view='count'`` counts
        # the windowed set; a ranked or link= search refuses rather
        # than drop the filter.
        closed_since: str | datetime | None = None,
        closed_until: str | datetime | None = None,
        # dispatch-injected (runtime.dispatch._resolve_uncited_exclude /
        # ._resolve_cited_include — ``search(uncited=<draft>)`` /
        # ``search(cited=<draft>)``), pre-resolved. Declared explicitly
        # (not swallowed by ``**_kw``) so a single-kind
        # search(kind=<this kind>, uncited=/cited=...) never silently
        # drops the filter — see the read-for-question loop (skill precis-read-for-question)
        # slice 4.
        exclude_ref_ids: list[int] | None = None,
        semantic_exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        # Pre-validated by the kind (memory: 'title' | 'body'); see
        # :meth:`_best_body_hits`.
        chunk_scope: str | None = None,
        # ``args={'include_speculative': True}`` — lift the
        # ``DREAM:speculative`` fence on the body-chunk search legs so a
        # reference sweep sees every live mention, not just
        # authoritative ones (gr826274). Applies to kinds whose prose
        # lives in chunks (``search_body_chunks``); a no-op elsewhere.
        include_speculative: bool = False,
        # ``args={'id_min': N}`` / ``args={'id_max': M}`` — bound the
        # result set to a ref-id range (gr514477: enumerate open gripes
        # "since id N"). Applies on every path: SQL on the listing and
        # count views, materialized into ``include_ref_ids`` on the
        # ranked paths. A lone bound is legal on either side.
        id_min: int | str | None = None,
        id_max: int | str | None = None,
        # ``args={'project': '<slug>'}`` — the gripe project axis
        # (gr543639), flattened to a kwarg like every other args= key.
        # Base refuses (:meth:`_fold_project_arg`); gripe overrides it.
        project: str | None = None,
        tag_prefixes: Any = ...,
        # ``args={'offset': N}`` — the cohort read's (view='full'|'body')
        # continuation cursor (gr676097); other listings page by page=.
        offset: int | str | None = None,
        comments: int | str | None = None,
        _cohort_scope: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Response:
        # Fold the ``q='*'`` match-all spelling before any view dispatch
        # (gr538071) — the shared helper's docstring says why. One door
        # for every numeric-ref kind that funnels through this search.
        _require_count_agg_view(agg, view)
        row_tag_prefixes = self._parse_tag_prefixes(tag_prefixes)
        q = fold_match_all_q(q)
        # ``view='ids'`` renders the same filtered set as one bare handle
        # per line — compact enough that a full page never mid-elides
        # under the result budget (gr514477). ``view='list'`` is the same
        # one-line-per-hit shape with the summary first line beside the
        # handle (gr515522): the triage listing a folded hit table can't
        # give at page_size=100. Both are intercepted before
        # ``plain_listing_view`` folds the spelling away.
        compact = view if view in ("ids", "list") else None
        if compact is not None:
            view = None
        view = plain_listing_view(view, self._search_view_names())
        id_lo, id_hi = _parse_id_range(id_min, id_max, kind=self.kind)
        closed_after_dt = _parse_window_bound(closed_since, "closed_since")
        closed_before_dt = _parse_window_bound(closed_until, "closed_until")
        closed_given = closed_after_dt is not None or closed_before_dt is not None
        if sort is not None:
            sort = sort.strip().lower()
            browse_sorts = {"prio", "recency"} | self.EXTRA_SORTS
            if (
                self.kind not in _BROWSE_SORT_KINDS
                or (
                    q
                    and q.strip()
                    and not (sort == "prio" and self.kind in {"todo", "gripe"})
                )
                or sort not in browse_sorts
            ):
                raise BadInput(
                    "ranked gripe/todo search accepts sort='prio'; other "
                    "workflow sorts apply to queryless browse",
                    next=f"use one of {sorted(browse_sorts)} without q=",
                )
        # A named browse sort also permits an unfiltered enumeration.
        # page=N → offset = (page-1) * page_size. Clamped to >= 0 so a
        # stray page=0 doesn't blow the query up. Mirrors the convention
        # in _paper_search.py's ranked search path.
        cohort_offset = offset
        try:
            offset = max(0, (int(page) - 1) * int(page_size))
        except (TypeError, ValueError):
            raise BadInput(
                "page=/page_size= must be integers, got "
                f"page={page!r}, page_size={page_size!r}",
                next=f"{render_verb('search', self.kind, page_size=100)}",
            ) from None

        # Resolve the per-kind STATUS default (e.g. gripe → 'open') into
        # the effective tag filter. An explicit status= always applies;
        # the implicit default only fires when the caller neither passed
        # status= nor already pinned a STATUS: tag; status='*' opts out.
        browse = (
            (not (q and q.strip()) or sort == "prio")
            and self.kind in _BROWSE_TERMINALS
            and link is None
        )
        explicit_state = (
            status is not None
            or closed_given
            or any(
                _tag_names_axis(t, "STATUS")
                or (self.kind == "alert" and _tag_names_axis(t, "alert-state"))
                for t in (tags or [])
            )
        )
        excluded = (
            _live_excluded_tags(self.kind) if browse and not explicit_state else []
        )
        if excluded:
            effective_tags, status_note = tags, "(default: live statuses)"
        else:
            effective_tags, status_note, status_excluded = self._apply_status_default(
                # A closed window with no status= reads as "the terminal
                # set" — '*' keeps the live-cohort default from
                # subtracting exactly the rows the caller asked for
                # (gr592737).
                "*" if closed_given and status is None else status,
                tags,
            )
            excluded = status_excluded

        # Validate at the agent boundary — symmetric with put(tags=...).
        # Pass kind= so per-kind axis enforcement catches
        # STATUS: filter queries against kinds that don't use STATUS.
        normalized_tags = Tag.normalize_filter(
            effective_tags, kind=self.kind, axis_in_use=self._axis_in_use
        )
        # The project axis (gripe, gr543639) folds into the resolved tag
        # set — a non-default value pins its ``project:<slug>`` tag, the
        # default value excludes every other ``project:<slug>`` in use.
        if project is not None:
            normalized_tags, excluded = self._fold_project_arg(
                project, normalized_tags, excluded
            )

        # ``view='count'``: the aggregate answer — one filtered total
        # plus per-facet counts — runs the same filters the listing/
        # ranked paths above resolved (status default, browse-terminal
        # exclusion, tags=, link=, ref-id include/exclude), so its
        # numbers match those views' "N of K" headers.
        if (
            view in ("full", "body")
            and self.cohort_read
            and not (q and q.strip())
            and link is None
        ):
            start = (
                _export_offset(cohort_offset, "offset")
                if cohort_offset is not None
                else offset
            )
            if since is not None or until is not None:
                raise BadInput(
                    "gripe exports take closure bounds, not creation bounds",
                    next='use "closed_since": "30d" or drop since=/until=',
                )
            filters = {
                "exclude_tags": excluded or None,
                "include_ref_ids": include_ref_ids,
                "exclude_ref_ids": exclude_ref_ids,
                "closed_after": closed_after_dt,
                "closed_before": closed_before_dt,
                "closed_values": self._closed_status_values() if closed_given else None,
                "id_min": id_lo,
                "id_max": id_hi,
            }
            # Keep the original selectors. A resolved default project or a
            # graph scope cannot be reconstructed from the positive tags.
            selectors = {
                "sort": sort,
                "id_min": id_lo,
                "id_max": id_hi,
                "closed_since": closed_after_dt.isoformat()
                if closed_after_dt
                else None,
                "closed_until": closed_before_dt.isoformat()
                if closed_before_dt
                else None,
                "project": project,
                "comments": comments,
                **(
                    _cohort_scope
                    if _cohort_scope is not None
                    else {
                        "include_ref_ids": include_ref_ids,
                        "exclude_ref_ids": exclude_ref_ids,
                    }
                ),
            }
            return self._cohort_view(
                normalized_tags or [],
                view=view,
                offset=start,
                order_key="closed_desc"
                if closed_given
                else self._order_key_for_sort(sort or self.browse_default_sort),
                filters=filters,
                status=status,
                original_tags=tags,
                selectors={k: v for k, v in selectors.items() if v is not None},
            )
        if comments is not None or cohort_offset is not None:
            raise BadInput(
                "comments and offset search args belong to queryless gripe exports",
                next='search {"t": "gripe", "status": "needs_spec", "view": "full"}',
            )
        if view is not None:
            if view != "count":
                raise BadInput(
                    f"unknown view {view!r} for {render_verb('search', self.kind)}",
                    options=["count", "meta", "tags", *self.extra_search_views],
                    next=(
                        f"{render_verb('search', self.kind, view='count', group_by='state')}"
                        " · view='meta' "
                        "(meta-key inventory) · view='tags' (tag counts)"
                    ),
                )
            return self._count_view(
                q=q,
                tags=normalized_tags,
                exclude_tags=excluded or None,
                status_note=status_note,
                link=link,
                group_by=group_by,
                agg=agg,
                sort=sort,
                exclude_ref_ids=exclude_ref_ids,
                include_ref_ids=include_ref_ids,
                since=since,
                until=until,
                closed_since=closed_after_dt,
                closed_until=closed_before_dt,
                id_min=id_lo,
                id_max=id_hi,
                page_size=page_size,
                page=page,
                status=status,
            )
        dated_listing = (
            (since is not None or until is not None)
            and not (q and q.strip())
            and not (link is not None and str(link).strip())
        )
        created_after_dt = (
            _parse_window_bound(since, "since") if dated_listing else None
        )
        created_before_dt = (
            _parse_window_bound(until, "until") if dated_listing else None
        )
        if (since is not None or until is not None) and not dated_listing:
            # A ranked or link= search cannot apply a creation window —
            # dispatch routes dated ranked searches to the source-search
            # primitive before this. Fail loudly rather than drop the
            # bound. A queryless listing applies it below (gr797062).
            raise BadInput(
                "since=/until= require a queryless listing without link= "
                "or view='count'",
                next=(
                    f"{render_verb('search', self.kind, view='count', since='<ISO>', until='<ISO>')}"
                    " — or a dated "
                    'cross-kind search: search {"q": "…", "since": "…"}'
                ),
            )
        if closed_given and (
            (q and q.strip()) or (link is not None and str(link).strip())
        ):
            raise BadInput(
                f"args={{'closed_since'/'closed_until'}} bound the closure "
                f"clock on a queryless {self._sense()} listing or "
                "view='count' — they don't narrow a ranked or link= search",
                next=(
                    f"{render_verb('search', self.kind, status='done', closed_since='<ISO>', closed_until='<ISO>')}"
                ),
            )

        # ``q=`` is optional when ``tags=`` is supplied — broad
        # usability pass 2026-05-30 (#7 / #13): an agent looking for
        # "everything I tagged ``foo``" had to pass an arbitrary
        # ``q='a'`` to make the filter fire, which then *ranked* the
        # hits by lexical match to ``'a'``. With ``tags=`` set we
        # degrade to a recency-ordered list, which is what the user
        # wanted in the first place.
        if q is None or not q.strip():
            if (
                link is not None
                and str(link).strip()
                and (id_lo is not None or id_hi is not None)
            ):
                raise BadInput(
                    "id_min=/id_max= do not narrow a link= listing — "
                    "the edge query has no ref-id filter",
                    next=f"{render_verb('search', self.kind, link=link)}",
                )
            if (
                normalized_tags
                or sort is not None
                or browse
                or excluded
                or closed_given
                or id_lo is not None
                or id_hi is not None
                or dated_listing
                # A resolved scope alone (under=/cited= with no q=/tags=)
                # is a complete listing shape — but never lets it steal
                # the link= branch: link + under must keep the edge
                # filter, not degrade to a subtree list (gr568264).
                or (link is None and (include_ref_ids is not None or exclude_ref_ids))
            ):
                return self._list_by_tags(
                    normalized_tags or [],
                    row_tag_prefixes=row_tag_prefixes,
                    page_size=page_size,
                    note=status_note,
                    offset=offset,
                    page=page,
                    sort=sort or self.browse_default_sort,
                    exclude_tags=excluded,
                    compact=compact,
                    id_min=id_lo,
                    id_max=id_hi,
                    include_ref_ids=include_ref_ids,
                    exclude_ref_ids=exclude_ref_ids,
                    closed_after=closed_after_dt,
                    closed_before=closed_before_dt,
                    closed_values=self._closed_status_values()
                    if closed_given
                    else None,
                    created_after=created_after_dt,
                    created_before=created_before_dt,
                )
            # gr311342: ``link=`` alone is a fully-determined filter (the
            # target ref is resolved to an exact id, not a fuzzy match),
            # so — unlike a bare/absent ``q=`` — it's a complete search
            # shape on its own. precis-job-help / precis-fix-gripe-help
            # document exactly this bare shape ("what jobs have run on
            # this gripe?": search(kind='job', link='gripe:42')), which
            # used to fall straight through to the "requires q= or
            # tags=" error below.
            if link is not None and str(link).strip():
                return self._list_by_link(
                    link,
                    row_tag_prefixes=row_tag_prefixes,
                    page_size=page_size,
                    note=status_note,
                    offset=offset,
                    page=page,
                    exclude_tags=excluded,
                    compact=compact,
                    include_ref_ids=include_ref_ids,
                    exclude_ref_ids=exclude_ref_ids,
                )
            # A kind may answer a truly bare ``search(kind=<K>)`` with
            # its natural recency listing instead of the refusal below
            # (gr709769: callers re-issued ``search(kind='job', page=1,
            # …)`` asking "what ran lately"). Reached only when every
            # listing-firing filter came back empty, so the override
            # sees at most page=/page_size=, a folded view='ids'/'list'
            # (``compact``) and a no-op status= spelling ('*'/'any').
            bare = self._bare_listing(
                status=status,
                mode=mode,
                group_by=group_by,
                compact=compact,
                page=page,
                page_size=page_size,
                row_tag_prefixes=row_tag_prefixes,
            )
            if bare is not None:
                return bare
            raise BadInput(
                "search requires q= or tags= or link=",
                next=(
                    f"{render_verb('search', self.kind, q='your query')} or "
                    f"{render_verb('search', self.kind, tags=['<tag>'])} or "
                    f"{render_verb('search', self.kind, link='<kind>:<id>')}"
                ),
            )

        # A ref-id range bounds the ranked paths through the same
        # ``include_ref_ids`` channel ``cited=``/``under=`` use —
        # materialized as the live ids inside [id_lo, id_hi] so a sparse
        # range never becomes a giant ANY() literal (gr514477).
        if id_lo is not None or id_hi is not None:
            include_ref_ids = self._include_ids_in_range(
                include_ref_ids, id_lo=id_lo, id_hi=id_hi
            )

        if sort == "prio":
            if mode is not None and mode.strip().lower() != "lexical":
                raise BadInput(
                    "priority text filtering uses lexical search",
                    next="pass mode='lexical', or drop sort= for relevance ranking",
                )
            return self._search_by_priority(
                q=q,
                tags=normalized_tags,
                exclude_tags=excluded or None,
                include_ref_ids=include_ref_ids,
                exclude_ref_ids=exclude_ref_ids,
                row_tag_prefixes=row_tag_prefixes,
                compact=compact,
                limit=page_size,
                offset=offset,
                status_note=status_note,
            )

        # Kinds whose prose lives in chunks (memory, gripe) search the
        # body/comment chunks grouped by ref rather than ``ref.title``.
        if self.search_body_chunks:
            return self._search_body_chunks(
                row_tag_prefixes=row_tag_prefixes,
                q=q,
                tags=normalized_tags,
                page_size=page_size,
                status_note=status_note,
                page=page,
                mode=mode,
                exclude_tags=excluded or None,
                exclude_ref_ids=exclude_ref_ids,
                semantic_exclude_ref_ids=semantic_exclude_ref_ids,
                include_ref_ids=include_ref_ids,
                chunk_scope=chunk_scope,
                compact=compact,
                include_speculative=include_speculative,
            )

        # Title lexical fused with a hybrid block leg (see
        # ``utils/ref_hybrid``). The title leg is retained rather than
        # replaced: kinds like ``todo`` are almost entirely chunk-less
        # (~2.7k refs, ~37 body chunks), so a block-only search would find
        # nearly nothing there.
        lexical_info: dict[str, bool] = {}
        hit_refs = fused_ref_hits(
            self.store,
            getattr(self.hub, "embedder", None),
            q=q,
            kind=self.kind,
            tags=normalized_tags,
            limit=page_size,
            mode=mode,
            exclude_tags=excluded or None,
            exclude_ref_ids=exclude_ref_ids,
            include_ref_ids=include_ref_ids,
            card_kinds=self.search_card_kinds,
            lexical_info_out=lexical_info,
        )
        search_trace.page(
            [search_trace.ref_handle(ref) for ref in hit_refs], rendered=True
        )
        if not hit_refs:
            tag_suffix = f" tagged {normalized_tags}" if normalized_tags else ""
            body = f"no {self._sense()} entries match {q!r}{tag_suffix}"
            # Surface the implicit status default so "no matches" can't be
            # misread as "no entries at all" when a STATUS filter was in play.
            if status_note:
                body += f"\n{status_note}"
            pointer = self._title_match_pointer(
                q,
                tags=normalized_tags,
                exclude_tags=excluded or None,
                exclude_ref_ids=exclude_ref_ids,
                include_ref_ids=include_ref_ids,
            )
            if pointer:
                body += f"\n{pointer}"
            # Empty searches should still teach the agent what to try
            # next — broaden the query, drop the tag filter (if any),
            # or fall back to the recent-list view.  Without this, a
            # small-model caller retries the same query, gives up, or
            # guesses at the wrong kind.  (MCP critic MINOR — empty-
            # result responses on search lack recovery hints.)
            nav: list[tuple[str, str]] = []
            nav.append(
                (
                    f"{render_verb('search', self.kind, q='broader term')}",
                    "loosen the query",
                )
            )
            if normalized_tags:
                nav.append(
                    (
                        f"{render_verb('search', self.kind, q=q)}",
                        "drop the tag filter",
                    )
                )
            nav.append(
                (
                    f"{render_verb('get', self.kind, id='/recent')}",
                    f"list recent {self._sense()} entries",
                )
            )
            body += render_next_section(nav)
            return Response(body=body, result_count=0)

        # Salience: heat the entries this page surfaced. Ref-level kinds
        # carry their salience on the card_combined chunk (ord=-1); kinds
        # without a card contribute nothing. No-op for dream-actor reads.
        self.store.chunks.bump_salience(
            self.store.chunks.card_chunk_ids([r.id for r in hit_refs])
        )

        # Total-hits header: a second COUNT(*) with the same WHERE
        # clause so the agent sees "10 of 1234 hits" when results are
        # capped by page_size. The MCP critic flagged the missing "of K"
        # readout as a pagination footgun (the agent couldn't tell
        # whether it had everything or just the first page).
        # ``count_refs_lexical`` counts the *lexical* population only. The
        # fused search can return rows it never saw (a semantic-only or
        # notation-leg hit), which would render the nonsense "3 of 0
        # matches" — so the floor is what we actually returned.
        title_total = self.store.count_refs_lexical(
            q=q,
            kind=self.kind,
            tags=normalized_tags,
            exclude_tags=excluded or None,
        )
        total = max(title_total, len(hit_refs))
        header = format_search_headline(
            n_returned=len(hit_refs),
            total=total,
            noun=f"{self._sense()} match",
            query=q,
        )
        table = (
            self._id_lines(
                hit_refs, titles=compact == "list", row_tag_prefixes=row_tag_prefixes
            )
            if compact
            else self._render_hits_table(hit_refs, row_tag_prefixes=row_tag_prefixes)
        )
        trunc = self._tag_truncation_note(
            normalized_tags,
            matched_total=total,
            q=q,
            exclude_tags=excluded or None,
            # The block leg can retry even when the title leg matched strictly.
            or_fallback=title_total == 0 and lexical_info.get("or_fallback", False),
        )
        parts = [header]
        if status_note:
            parts.append(status_note)
        if trunc:
            parts.append(trunc)
        if total > len(hit_refs) and (
            facets := self._facet_line(
                normalized_tags or [],
                exclude_tags=excluded or None,
                id_min=None,
                id_max=None,
                include_ref_ids=include_ref_ids,
                exclude_ref_ids=exclude_ref_ids,
                q=q,
            )
        ):
            parts.append(facets)
        parts.append(table)
        return Response(
            body="\n".join(parts),
            result_count=len(hit_refs),
            result_ids=[int(r.id) for r in hit_refs],
        )

    def _search_by_priority(
        self,
        *,
        q: str,
        tags: list[str] | None,
        exclude_tags: list[str] | None,
        include_ref_ids: list[int] | None,
        exclude_ref_ids: list[int] | None,
        row_tag_prefixes: tuple[str, ...] | None,
        compact: str | None,
        limit: int,
        offset: int,
        status_note: str,
    ) -> Response:
        # Take one extra match per leg so the merged window can indicate
        # another page without an exact count across title and body.
        filters: dict[str, Any] = dict(
            q=q,
            kind=self.kind,
            tags=tags,
            exclude_tags=exclude_tags,
            include_ref_ids=include_ref_ids,
            exclude_ref_ids=exclude_ref_ids,
            limit=offset + limit + 1,
        )
        titles = self.store.search_refs_lexical(**filters, prioritize=True, fence=True)
        chunks = self.store.chunks.search_chunks_lexical(
            **filters, prioritize_refs=True, card_kinds=self.search_card_kinds
        )
        matches = {ref.id: (ref, score) for ref, score in titles}
        for _, ref, score in chunks:
            if ref.id not in matches or score > matches[ref.id][1]:
                matches[ref.id] = (ref, score)
        ordered = sorted(
            matches.values(),
            key=lambda pair: (
                pair[0].prio if pair[0].prio is not None else 5,
                -pair[1],
                -pair[0].id,
            ),
        )
        refs = [ref for ref, _ in ordered[offset : offset + limit]]
        search_trace.page([search_trace.ref_handle(ref) for ref in refs], rendered=True)
        header = f"# {len(refs)} {self._sense()} matches for {q!r} (by prio)"
        if len(ordered) > offset + limit:
            header += " — more matches on the next page"
        lines = [header]
        if status_note:
            lines.append(status_note)
        if refs:
            lines.append(
                self._id_lines(
                    refs, titles=compact == "list", row_tag_prefixes=row_tag_prefixes
                )
                if compact
                else self._render_hits_table(refs, row_tag_prefixes=row_tag_prefixes)
            )
        return Response(
            body="\n".join(lines),
            result_count=len(refs),
            result_ids=[int(ref.id) for ref in refs],
        )

    def _bare_listing(
        self,
        *,
        status: str | None,
        mode: str | None,
        group_by: str | list[str] | None,
        compact: str | None,
        page: int,
        page_size: int,
        row_tag_prefixes: tuple[str, ...] | None = None,
    ) -> Response | None:
        """A truly bare ``search(kind=<K>)`` — no ``q=``/``tags=``/``link=``
        or any other narrowing filter — as a listing, or ``None`` to keep
        the "requires q= or tags= or link=" refusal.

        Called from :meth:`search` only after every listing-firing filter
        came back empty, so an override never steals a shape the ranked /
        tag / link paths already serve (gr709769). Job answers with its
        plain filtered listing — the same recency page a queryless
        ``since=``/``until=`` takes. ``row_tag_prefixes`` is the parsed
        ``args={'tag_prefixes': …}`` row selection, already validated by
        :meth:`search`; an override that renders tag chips must honor it
        rather than silently drop it."""
        return None

    def _fold_project_arg(
        self,
        project: str,
        tags: list[str] | None,
        excluded: list[str],
    ) -> tuple[list[str] | None, list[str]]:
        """Fold ``args={'project': '<slug>'}`` into ``(tags, excluded)``.

        Gripe-only (gr543639 — the ``project:<slug>`` open axis). Every
        other kind refuses rather than silently dropping the filter.
        """
        raise BadInput(
            f'{render_verb("search", self.kind)} takes no "project": "<project>" — '
            "only gripe carries a project axis",
            next='search {"t": "gripe", "project": "<slug>"}',
        )

    def _apply_status_default(
        self, status: str | None, tags: list[str] | None
    ) -> tuple[list[str] | None, str, list[str]]:
        """Fold the per-kind STATUS default into the effective tag filter.

        Returns ``(effective_tags, note, excluded_status_tags)``.
        ``note`` is a one-line hint naming the implicit default so it is
        *visible* in the response (empty when no default was applied).
        ``excluded_status_tags`` are the caller's ``status='!v'``
        exclusions in canonical tag form — they ride the
        ``exclude_tags`` store channel (gr496191). Rules:

        * an explicit ``status=`` (not ``'*'``) always applies, and wins
          over any ``STATUS:`` tag the caller also passed — the
          conflicting tag is dropped rather than AND-ed into an
          unsatisfiable filter (a ref carries one STATUS value);
        * ``status='*'`` opts out of the status shorthand (a caller's own
          ``STATUS:`` tag, if any, still stands);
        * ``status='!v'`` (or a list of negations, ``'!a|!b'``) excludes
          those status values — an exclusion is not expressible as a
          positive tag AND, so it bypasses ``tags=`` entirely;
        * a spelling in :attr:`live_status_spellings` (gripe: ``'open'``)
          selects the live cohort — every non-terminal value — as a
          ``_BROWSE_TERMINALS`` exclusion rather than a literal tag pin
          (gr530682);
        * :attr:`default_search_status` fires only when the caller passed
          no ``status=`` *and* did not already pin a ``STATUS:`` tag — so
          it never fights an explicit choice or silently drops one.

        The ``STATUS:`` prefix check is case-sensitive to match
        :meth:`Tag.parse_strict`, which only treats an uppercase prefix
        as the closed axis (a mixed-case ``Status:`` parses as an open
        tag, so it must not suppress the default).
        """
        axis = "alert-state" if self.kind == "alert" else "STATUS"
        vocab_set: frozenset[str] | None = (
            frozenset({"open", "resolved"})
            if self.kind == "alert"
            else _KIND_STATUS_VALUES.get(self.kind)
        )
        # ``status='!v'`` excludes rather than selects (gr496191): a
        # separator-joined all-negated list unions the exclusions. The
        # exclusion covers refs carrying *no* status tag too — "not
        # wontfix" is true of an untagged gripe.
        if status is not None:
            parts = [p.strip() for p in re.split(r"[,|;]", status) if p.strip()]
            if parts and all(p.startswith("!") for p in parts):
                vals = []
                for p in parts:
                    v = _strip_status_axis(p[1:].strip())
                    if self.kind == "alert" and v == "closed":
                        v = "resolved"
                    vals.append(self.status_aliases.get(v, v))
                bad = [
                    v
                    for v in vals
                    if not v or (vocab_set is not None and v not in vocab_set)
                ]
                if bad:
                    raise BadInput(
                        f"invalid status= value for kind {self.kind!r}: '{bad[0]}'",
                        options=sorted(vocab_set) if vocab_set else None,
                        next=(
                            f"{render_verb('search', self.kind, status='*')} for every "
                            "status, or status='!<value>' to exclude one"
                        ),
                    )
                return (
                    list(tags) if tags else None,
                    f"(status: all except {', '.join(vals)})",
                    [f"{axis}:{v}" for v in vals],
                )
        if self.kind == "alert" and status is not None and status != "*":
            state = "resolved" if status == "closed" else status
            if state not in {"open", "resolved"}:
                raise BadInput(
                    "alert status must be open, resolved, closed or *",
                    next='search {"t": "alert", "status": "*"}',
                )
            alert_tags = [
                t for t in (tags or []) if not _tag_names_axis(t, "alert-state")
            ]
            alert_tags.append(f"alert-state:{state}")
            return alert_tags, "", []
        effective: list[str] = list(tags) if tags else []
        has_status_tag = any(_tag_names_axis(t, "STATUS") for t in effective)
        explicit = status is not None
        resolved = (status if explicit else self.default_search_status) or ""
        resolved = _strip_status_axis(resolved.strip())
        resolved = self.status_aliases.get(resolved, resolved)
        # 'any'/'all' are the spellings agents reach for meaning "no
        # status filter" — map them onto the '*' opt-out (gr484229).
        if explicit and resolved.lower() in ("any", "all"):
            resolved = "*"
        # A separator-joined list can't be expressed — tags AND, and a ref
        # carries exactly one STATUS value. Say so and name the opt-out.
        # `|`/`;` count too: kind descriptions spell the vocabulary as
        # ``open|triaged|…``, which agents paste verbatim (gr489410).
        kind_values = _KIND_STATUS_VALUES.get(self.kind)
        vocab = (
            f" (valid for kind={self.kind!r}: {', '.join(sorted(kind_values))})"
            if kind_values
            else ""
        )
        if explicit and re.search(r"[,|;]", resolved):
            raise BadInput(
                f"status= takes one value, got {status!r}{vocab}",
                next=(
                    f"{render_verb('search', self.kind, status='*')} for every "
                    "status, run one search per value, or "
                    "status='!<value>' to exclude a status"
                ),
            )
        # A hyphenated spelling resolves to the canonical underscore
        # value (gr543698's needs_spec, the spelling Reto/agents reach
        # for) — tried only after the exact match misses, so 'won't-do'
        # and friends are untouched.
        if (
            explicit
            and resolved
            and kind_values is not None
            and resolved not in kind_values
            and resolved.replace("-", "_") in kind_values
        ):
            resolved = resolved.replace("-", "_")
        note = ""
        if (
            explicit
            and resolved
            and resolved != "*"
            and kind_values is not None
            and resolved not in kind_values
        ):
            # Fail here rather than in the later tag normalisation — this
            # hint can name the '*'/'any' opt-out the generic tag error
            # can't (STATUS:* is meaningless as a stored tag; gr484229).
            raise BadInput(
                f"invalid status= value for kind {self.kind!r}: {resolved!r}",
                options=sorted(kind_values),
                next=(
                    f"status='*' (or 'any') covers all statuses — "
                    f"{render_verb('search', self.kind, status='*')}"
                ),
            )
        if resolved and resolved != "*" and (explicit or not has_status_tag):
            # Explicit status wins outright: drop any caller STATUS: tag so
            # two conflicting closed-axis values can't AND to zero rows.
            # ``_tag_names_axis`` sees both polarities — a '!STATUS:x'
            # exclusion is a STATUS constraint too (gr568354).
            if explicit and has_status_tag:
                effective = [t for t in effective if not _tag_names_axis(t, "STATUS")]
            if (
                resolved in self.live_status_spellings
                and self.kind in _BROWSE_TERMINALS
            ):
                # 'open' names the live cohort, not the literal tag —
                # exclusions ride the same channel status='!v' uses.
                note = (
                    f"(default status={resolved!r} — live: every non-terminal "
                    f"STATUS; status='*' for all)"
                    if not explicit
                    else (
                        f"(status={resolved!r}: live — every non-terminal "
                        f"STATUS; the literal is tags=['STATUS:{resolved}'])"
                    )
                )
                return (
                    effective or None,
                    note,
                    _live_excluded_tags(self.kind),
                )
            tag_str = f"STATUS:{resolved}"
            if tag_str not in effective:
                effective.append(tag_str)
            if not explicit:
                note = (
                    f"(default status={resolved!r} — pass status='*' for all statuses)"
                )
        return (effective or None, note, [])

    def _tag_truncation_note(
        self,
        tags: list[str] | None,
        *,
        matched_total: int,
        q: str,
        or_fallback: bool = False,
        exclude_tags: list[str] | None = None,
    ) -> str:
        """Warn when a ``q=`` narrowed a tag/status-scoped enumeration.

        With a scope filter present (``tags=`` and/or ``exclude_tags`` —
        the latter covering the browse-terminal and ``status='!v'``
        exclusions), ``q=`` is a *filter* over the scoped set — a ref
        must lexically match ``q`` to appear — not merely an ordering.
        So the returned count can fall far below the scoped population,
        silently; this cue makes that visible (the whole point of the
        fix behind it). An OR retry instead names the loose any-word
        universe, even when it covers the entire scope. Otherwise returns
        ``''`` when the search is unscoped or ``q`` did not drop anything.
        """
        fallback_note = (
            f"q ran as ANY of its {len(q.split())} words (no entry holds all of them), "
            f"so {matched_total} is a loose superset; next: for all-words matching "
            "quote the phrase or cut q to 1-2 words"
            if or_fallback
            else ""
        )
        if not tags and not exclude_tags:
            return fallback_note
        scope_total = self.store.count_refs(
            kind=self.kind, tags=tags, exclude_tags=exclude_tags
        )
        if scope_total <= matched_total:
            return fallback_note
        # Re-spell the normalized filter as caller spellings — the
        # ``~``/``=OPEN:`` emissions don't parse back, so a replayed
        # call carrying them filters a different set (gr802627 review).
        echo = [tag_filter_echo(t) for t in tags or []]
        scope = f" tagged {echo}" if echo else ""
        status_values = None
        if exclude_tags and set(exclude_tags) != set(_live_excluded_tags(self.kind)):
            # An exclusion the plain browse doesn't already apply (a
            # caller's status='!v' — even a subset of the terminals —
            # selects a different set than the live browse) must ride
            # along or the drop-q enumeration would change scope.
            status_values = "|".join(f"!{t.split(':', 1)[1]}" for t in exclude_tags)
        query_note = fallback_note or "here q filters, it does not just order"
        return (
            f"⚠ {matched_total} of {scope_total} {self._sense()} entries{scope} "
            f"also match q={q!r} — {query_note}. To enumerate all {scope_total}, drop q: "
            f"{
                render_verb(
                    'search',
                    self.kind,
                    tags=echo or None,
                    status=status_values,
                )
            }"
        )

    def _count_view(
        self,
        *,
        q: str | None,
        tags: list[str] | None,
        exclude_tags: list[str] | None,
        status_note: str,
        link: str | None,
        group_by: Any,
        agg: str | None = None,
        sort: str | None,
        exclude_ref_ids: list[int] | None,
        include_ref_ids: list[int] | None,
        since: str | datetime | None = None,
        until: str | datetime | None = None,
        closed_since: str | datetime | None = None,
        closed_until: str | datetime | None = None,
        meta_eq: tuple[str, str] | None = None,
        id_min: int | None = None,
        id_max: int | None = None,
        page_size: int = 10,
        page: int = 1,
        # Continuation spelling (td595880): ``status`` is the caller's
        # verbatim ``status=`` — the paged ``next:`` call replays it, since
        # a folded-away '*' would otherwise re-acquire the kind's implicit
        # status default on the next page. ``next_top``/``next_args`` add
        # spellings the resolved filter set can't re-express (job's
        # ``under=`` scope top-level, ``job_type=`` inside ``args={}``);
        # ``next_drop`` suppresses a resolved channel (the under= scope's
        # materialised job-id list) when a better spelling replaced it.
        status: str | None = None,
        next_top: dict[str, Any] | None = None,
        next_args: dict[str, Any] | None = None,
        next_drop: Collection[str] = (),
    ) -> Response:
        """``search(kind=K, view='count')`` — filtered total + facet counts.

        The aggregate counterpart of the listing/ranked paths (gr472990
        case a): the total matches ``count_refs``/``count_refs_lexical``
        — the same numbers the hit-page headers report — and ``group_by=``
        adds ``GROUP BY`` facets (``state``, ``meta.<key>``,
        ``tag:<axis>``; ``_parse_count_facets``). Refs missing a facet
        value land in ``(none)`` rather than vanishing, so group counts
        can sum past the total only when one ref carries several tags in
        an open axis.

        The facet rows page like a listing: ``page_size`` rows per page,
        ``page`` the window (gr592971 — both were accepted but ignored,
        so a facet wider than the render budget truncated at ~24 groups
        with no way through). Rows past the window fold into one
        ``other: N groups, M entries`` tail naming the hidden groups;
        its ``next:`` is the next page's call.
        """
        if sort is not None:
            raise BadInput(
                "sort= doesn't apply to view='count' — groups order by "
                "count, descending",
                next=f"{render_verb('search', self.kind, view='count', group_by='state')}",
            )
        facets = _parse_count_facets(group_by)
        aggs = _parse_count_aggs(agg, facets)
        since_dt = _parse_window_bound(since, "since")
        until_dt = _parse_window_bound(until, "until")
        closed_after_dt = _parse_window_bound(closed_since, "closed_since")
        closed_before_dt = _parse_window_bound(closed_until, "closed_until")
        closed_engaged = closed_after_dt is not None or closed_before_dt is not None
        link_ref_id: int | None = None
        link_label = ""
        if link is not None and str(link).strip():
            link = canonical_python_target(str(link), hub=self.hub)
            target = parse_link_target(str(link), store=self.store)
            link_ref_id = target.ref_id
            link_label = handle_registry.try_format(target.kind, target.ref_id) or str(
                link
            )
        total, groups = self.store.count_refs_facets(
            kind=self.kind,
            tags=tags,
            exclude_tags=exclude_tags,
            q=q,
            # Body-chunk kinds (gripe, memory) rank on chunk text, not
            # the title — the count must filter the same set, including
            # the synthetic card kinds the kind opted into.
            q_in_chunks=self.search_body_chunks,
            q_card_kinds=self.search_card_kinds,
            link_ref_id=link_ref_id,
            include_ref_ids=include_ref_ids,
            exclude_ref_ids=exclude_ref_ids,
            facets=facets,
            aggs=aggs,
            group_limit=_COUNT_GROUP_LIMIT,
            since=since_dt,
            until=until_dt,
            closed_after=closed_after_dt,
            closed_before=closed_before_dt,
            closed_values=self._closed_status_values() if closed_engaged else None,
            id_min=id_min,
            id_max=id_max,
            meta_eq=meta_eq,
        )

        filters: list[str] = []
        if q and q.strip():
            filters.append(f"q={q!r}")
        if tags:
            filters.append(f"tags={tags!r}")
        if link_label:
            filters.append(f"linked to {link_label}")
        if meta_eq is not None:
            filters.append(f"meta.{meta_eq[0]}={meta_eq[1]!r}")
        if since_dt is not None or until_dt is not None:
            lo = since_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if since_dt else "…"
            hi = until_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if until_dt else "…"
            filters.append(f"created [{lo}, {hi})")
        if closed_engaged:
            lo = (
                closed_after_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                if closed_after_dt
                else "…"
            )
            hi = (
                closed_before_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                if closed_before_dt
                else "…"
            )
            filters.append(f"closed [{lo}, {hi})")
        head = f"# {total} {self._sense()} entr{'y' if total == 1 else 'ies'}"
        if filters:
            head += f" ({', '.join(filters)})"
        parts = [head]
        if status_note:
            parts.append(status_note)
        if (
            (label := _hidden_excluded_label(self.kind, exclude_tags or [])) is not None
            and not (q and q.strip())
            and link_ref_id is None
            and include_ref_ids is None
            and not exclude_ref_ids
        ):
            # Same "hidden terminals" readout _list_by_tags gives the
            # browse view — suppressed once extra filters make the
            # subtraction meaningless, and on a caller's own
            # status='!v' exclusion the "terminal" wording would lie.
            hidden = self.store.count_refs(kind=self.kind, tags=tags) - total
            if hidden > 0:
                parts.append(f"{hidden} {label} entries hidden; status='*' to include")
        if facets:
            try:
                ps, pg = int(page_size), int(page)
            except (TypeError, ValueError):
                ps, pg = 0, 0
            if ps < 1 or pg < 1:
                raise BadInput(
                    "page=/page_size= must be positive integers on "
                    f"view='count', got page={page!r}, page_size={page_size!r}",
                    next=f"{render_verb('search', self.kind, view='count', page_size=100)}",
                )
            parts.append("")
            pages = max(1, -(-len(groups) // ps))
            page_note = f" — page {pg} of {pages}" if len(groups) > ps or pg > 1 else ""
            parts.append(
                " × ".join(_count_facet_label(f) for f in facets) + f":{page_note}"
            )
            offset = (pg - 1) * ps
            window = groups[offset : offset + ps]
            for row in window:
                parts.append(
                    self._count_group_line(row, facets)
                    + _count_agg_cells(aggs, row[2].aggregates)
                )
            hidden_rows = groups[offset + len(window) :]
            if hidden_rows:
                parts.append(
                    self._count_groups_overflow(
                        hidden_rows,
                        facets,
                        next_call=self._count_next_call(
                            group_by=group_by,
                            page=pg + 1,
                            page_size=ps,
                            q=q,
                            status=status,
                            tags=tags,
                            exclude_tags=exclude_tags,
                            link=link,
                            since=since_dt,
                            until=until_dt,
                            closed_since=closed_after_dt,
                            closed_until=closed_before_dt,
                            id_min=id_min,
                            id_max=id_max,
                            include_ref_ids=include_ref_ids,
                            exclude_ref_ids=exclude_ref_ids,
                            extra_top=next_top,
                            extra_args={**(next_args or {}), "agg": agg}
                            if agg is not None
                            else next_args,
                            drop=next_drop,
                        ),
                        sql_capped=len(groups) == _COUNT_GROUP_LIMIT,
                    )
                )
            elif not window and groups:
                parts.append(
                    f"  (page {pg} is past the end — {len(groups)} groups, "
                    f"{pages} page(s) of {ps})"
                )
            elif len(groups) == _COUNT_GROUP_LIMIT:
                parts.append(f"  … (top {_COUNT_GROUP_LIMIT} groups by count)")
        else:
            parts.append("")
            parts.append(
                render_next_section(
                    [
                        (
                            f"{render_verb('search', self.kind, view='count', group_by='state')}",
                            "same filter, counted by STATUS",
                        ),
                        (
                            '"group_by": "meta.<key>" or \'tag:<axis>\'',
                            "facet by a meta field or a tag axis",
                        ),
                        (
                            "since='<ISO-date>' / until='<ISO-date>'",
                            "bound the counted set to a created_at window",
                        ),
                    ]
                ).lstrip("\n")
            )
        extra = self._count_view_extra(
            q=q,
            tags=tags,
            exclude_tags=exclude_tags,
            link_ref_id=link_ref_id,
            include_ref_ids=include_ref_ids,
            exclude_ref_ids=exclude_ref_ids,
            since=since_dt,
            until=until_dt,
            meta_eq=meta_eq,
            total=total,
        )
        if extra:
            parts.append("")
            parts.append(extra)
        return Response(body="\n".join(parts), result_count=total)

    def _count_group_line(
        self,
        row: tuple[tuple[str | None, ...], int, Any],
        facets: list[tuple[str, str]],
    ) -> str:
        """One facet row of ``view='count'`` — ``label: n`` by default.

        ``row`` is a ``count_refs_facets`` group ``(values, count,
        FacetSpan)``; a kind can override to render the span too (the
        job kind's newest/oldest member per group, gr536316).
        """
        vals, n = row[0], row[1]
        return f"  {_count_group_label(vals, facets)}: {n}"

    def _count_other_tail(
        self,
        hidden: list[tuple[tuple[str | None, ...], int, Any]],
        facets: list[tuple[str, str]],
        *,
        more: bool = False,
    ) -> str:
        """``other: N groups, M <kind> entries (names…)`` — the collapsed
        tail of a paged count facet (gr592971).

        ``hidden`` is the group rows after the current page window;
        their counts sum to M (open-axis groups can sum past the total —
        the same double-count the rows themselves carry). Names spell
        out until :data:`_COUNT_OTHER_NAMES_BUDGET`, then fold into a
        ``+K more`` marker — the ``next:`` page call is the full
        enumeration. ``more`` flags a possible tail beyond the SQL-side
        ``_COUNT_GROUP_LIMIT`` (the group count is a floor, not exact).
        """
        names: list[str] = []
        used = 0
        dropped = 0
        for vals, _n, _span in hidden:
            label = _count_group_label(vals, facets)
            cost = len(label.encode("utf-8")) + 2
            if names and used + cost > _COUNT_OTHER_NAMES_BUDGET:
                dropped += 1
                continue
            names.append(label)
            used += cost
        total = sum(int(n) for _v, n, _s in hidden)
        text = (
            f"other: {len(hidden)}{'+' if more else ''} groups, "
            f"{total} {self._sense()} entries"
        )
        if names:
            text += f" ({', '.join(names)}{f', … +{dropped}' if dropped else ''})"
        return text

    def _count_next_call(
        self,
        *,
        group_by: Any,
        page: int,
        page_size: int,
        q: str | None,
        status: str | None,
        tags: list[str] | None,
        exclude_tags: list[str] | None,
        link: str | None,
        since: datetime | None,
        until: datetime | None,
        closed_since: datetime | None,
        closed_until: datetime | None,
        id_min: int | None,
        id_max: int | None,
        include_ref_ids: list[int] | None,
        exclude_ref_ids: list[int] | None,
        extra_top: dict[str, Any] | None,
        extra_args: dict[str, Any] | None,
        drop: Collection[str],
    ) -> str:
        """The paged count's ``next:`` call — the same filtered
        population one page deeper (td595880: it used to re-run the
        facet bare, silently counting a different set).

        Every active filter replays in the spelling that survives the
        verb boundary — the core params ``q``/``status``/``tags``/
        ``page_size`` top-level; ``link``/``since``/``until``, ``page``,
        ``group_by`` and the ref-id channels inside ``args={}`` (the
        one location for every non-core key, gr608575). Two
        re-spellings:

        * the resolved ``exclude_tags`` fold into ``tags=[…, '!STATUS:x']``
          — a replayed ``status=`` re-derives the exclusions it owns (the
          STATUS-axis ``!`` entries strip and re-form identically), and
          the ``!`` entries carry what no status spelling re-expresses:
          the implicit live-cohort default and the gripe ``project=``
          exclusion;
        * ``since``/``until`` emit the resolved instant, not the
          caller's spelling — ``since='24'`` re-read relative to the
          next call's now would slide the counted window.
        """
        top: dict[str, Any] = {}
        if q and q.strip():
            top["q"] = q
        if status is not None:
            top["status"] = status
        # ``tags`` arrives normalized — re-spell each entry back to a
        # caller spelling (:func:`tag_filter_echo`): ``~``/``=OPEN:``
        # emissions don't parse back, so a replayed page carrying
        # them filters a different set (gr802627 review).
        replay_tags = [tag_filter_echo(t) for t in tags or []]
        replay_tags += [f"!{t}" for t in exclude_tags or []]
        if replay_tags:
            top["tags"] = replay_tags
        for key in drop:
            top.pop(key, None)
        top.update(extra_top or {})
        args: dict[str, Any] = {}
        if link is not None and str(link).strip():
            args["link"] = link
        if since is not None:
            args["since"] = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        if until is not None:
            args["until"] = until.strftime("%Y-%m-%dT%H:%M:%SZ")
        if closed_since is not None:
            args["closed_since"] = closed_since.strftime("%Y-%m-%dT%H:%M:%SZ")
        if closed_until is not None:
            args["closed_until"] = closed_until.strftime("%Y-%m-%dT%H:%M:%SZ")
        if group_by is not None:
            # Kinds that normalise the facet list before _count_view
            # (job's ``job_type`` → ``meta.job_type`` rewrite hands a
            # list) re-emit the comma spelling the caller could have
            # written — one term collapses to the bare scalar.
            args["group_by"] = (
                ",".join(str(t) for t in group_by)
                if isinstance(group_by, list)
                else group_by
            )
        if id_min is not None:
            args["id_min"] = id_min
        if id_max is not None:
            args["id_max"] = id_max
        if include_ref_ids:
            args["include_ref_ids"] = sorted({int(i) for i in include_ref_ids})
        if exclude_ref_ids:
            args["exclude_ref_ids"] = sorted({int(i) for i in exclude_ref_ids})
        for key in drop:
            args.pop(key, None)
        args.update(extra_args or {})
        args["page"] = page
        return render_verb(
            "search",
            self.kind,
            view="count",
            **top,
            args=args,
            page_size=page_size,
        )

    def _count_groups_overflow(
        self,
        hidden: list[tuple[tuple[str | None, ...], int, Any]],
        facets: list[tuple[str, str]],
        *,
        next_call: str,
        sql_capped: bool,
    ) -> str:
        """One-line stand-in for facet rows past the current page.

        The collapsed ``other:`` tail (gr592971) plus a working
        ``next:`` — the next page of the same facet over the same
        filtered set — so an agent that hit the wall has a real call
        to make, not a dead end. Kinds with their own narrowing
        filters (the job kind's ``job_type=``/``since=``) override the
        wording.
        """
        tail = self._count_other_tail(hidden, facets, more=sql_capped)
        line = f"  {tail} — next: {next_call}"
        if sql_capped:
            line += (
                f"; only the top {_COUNT_GROUP_LIMIT} groups are counted — "
                "narrow the filter set for the rest"
            )
        return line

    def _count_view_extra(
        self,
        *,
        q: str | None,
        tags: list[str] | None,
        exclude_tags: list[str] | None,
        link_ref_id: int | None,
        include_ref_ids: list[int] | None,
        exclude_ref_ids: list[int] | None,
        since: datetime | None,
        until: datetime | None,
        meta_eq: tuple[str, str] | None,
        total: int,
    ) -> str:
        """Optional per-kind trailer on ``view='count'`` (default: none).

        Called with the same resolved filter set the count ran under, so a
        kind can append a bounded drill into that set — the job handler's
        top-error-heads-per-failing-type block. Returns "" for no trailer.
        """
        return ""

    def _include_ids_in_range(
        self,
        include_ref_ids: list[int] | None,
        *,
        id_lo: int | None,
        id_hi: int | None,
    ) -> list[int]:
        """Fold an ``id_min``/``id_max`` bound into ``include_ref_ids``.

        The ranked paths filter on the explicit id-list channel
        (``cited=``/``uncited=``/``under=`` arrive the same way), so the
        range materializes as the live ids inside it — intersected with
        any restriction a caller or earlier facet already set.
        """
        count = self.store.count_refs(kind=self.kind, id_min=id_lo, id_max=id_hi)
        if count > _ID_RANGE_HITS_CAP:
            listing_view = "index" if self.kind == "memory" else "ids"
            raise BadInput(
                f"the id range covers {count} {self._sense()} entries — "
                "too many to bound a ranked search",
                next=(
                    f"narrow the range, or enumerate it: "
                    f"{render_verb('search', self.kind, view=listing_view, id_min='<id_min>', id_max='<id_max>')}"
                ),
            )
        in_range = (
            {
                r.id
                for r in self.store.list_refs(
                    kind=self.kind, id_min=id_lo, id_max=id_hi, limit=count or 1
                )
            }
            if count
            else set()
        )
        merged = (
            in_range if include_ref_ids is None else in_range & set(include_ref_ids)
        )
        return sorted(merged)

    def _id_lines(
        self,
        refs: list[Ref],
        *,
        titles: bool = False,
        row_tag_prefixes: tuple[str, ...] | None = None,
    ) -> str:
        """``view='ids'``/``view='list'`` body: one line per ref.

        Compact on purpose (gr514477): a full page of these never
        mid-elides under the result budget, so the filtered set is
        enumerable verbatim — e.g. every open gripe's id. ``titles``
        (``view='list'``, gr515522) puts the summary first line beside
        the handle so a triage read sees what each id *is* — still one
        line per hit, never a folded body.
        """
        chip_map = (
            tag_chips.chips_bulk(
                self.store,
                {int(r.id): self.kind for r in refs},
                keep=row_tag_prefixes
                if row_tag_prefixes is not None
                else self.list_row_tag_prefixes,
            )
            if titles
            else {}
        )
        # ``view='ids'`` (``titles=False``) is one bare handle per line —
        # callers feed the lines back as ``id=``, so no size column
        # (precis-gripe-help's contract). ``view='list'`` is the human
        # browse view and does carry it.
        sizes = (
            self.store.chunks.body_byte_counts([r.id for r in refs]) if titles else {}
        )
        lines = []
        for r in refs:
            handle = handle_registry.try_format(self.kind, r.id) or str(r.id)
            if titles:
                summary, _rest = _extract_summary(r.title or "")
                if summary:
                    handle = f"{handle}  {summary}"
                chips = chip_map.get(int(r.id))
                if chips:
                    handle = f"{handle}  {chips}"
                if sz := size_cell(sizes.get(int(r.id), 0)):
                    handle = f"{handle}\t{sz}"
            lines.append(handle)
        return "\n".join(lines)

    def _order_key_for_sort(self, sort: str) -> str:
        """``sort=`` name → the ``list_refs`` ``order_by`` key.

        ``prio`` takes the kind's PRIO tie-break (``prio_order_by``); a
        handler-declared :attr:`EXTRA_SORTS` value names its per-kind
        ``<kind>_<sort>`` key on ``Store._LIST_ORDER_BY`` (gripe's
        ``gripe_drain`` and friends, gr595573); anything else is recency.
        """
        if sort == "prio":
            return self.prio_order_by
        if sort in self.EXTRA_SORTS:
            return f"{self.kind}_{sort}"
        return "updated_desc"

    def _closed_status_values(self) -> list[str] | None:
        """The terminal ``STATUS`` values this kind's closure clock
        reads as "closed" — the same set the live-cohort browse
        subtracts (:data:`_BROWSE_TERMINALS`), minus the axis prefix.
        ``None`` for kinds with no lifecycle set (the store then applies
        its own default)."""
        terms = [
            t.split(":", 1)[1]
            for t in _BROWSE_TERMINALS.get(self.kind, ())
            if t.startswith("STATUS:")
        ]
        return terms or None

    def _list_by_tags(
        self,
        tags: list[str],
        *,
        page_size: int,
        note: str = "",
        offset: int = 0,
        page: int = 1,
        sort: str = "recency",
        exclude_tags: list[str] | None = None,
        more_call: str = "",
        compact: str | None = None,
        id_min: int | None = None,
        id_max: int | None = None,
        include_ref_ids: list[int] | None = None,
        exclude_ref_ids: list[int] | None = None,
        closed_after: datetime | None = None,
        closed_before: datetime | None = None,
        closed_values: list[str] | None = None,
        row_tag_prefixes: tuple[str, ...] | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
    ) -> Response:
        """List refs matching ``tags`` in the requested browse order.

        Reached when ``search(kind=K, tags=[...])`` is called without
        ``q=`` — the right shape for "show me everything I tagged X".
        Next normally offers ranked search. If a positive ``PRIO:``
        filter leaves a workflow listing empty, the suggestions use the
        remaining tags and label the priority sort as a fresh browse
        with default scope. ``note`` is an optional one-liner (e.g. the
        implicit-status-default hint) shown under the header.

        ``offset``/``page`` (1-based) window the ordered list —
        threaded from ``search()``'s ``page=`` so ``page=2`` actually
        advances past page 1's rows instead of silently re-showing them
        (gripe gr204291: ``page=`` was accepted but dropped on the floor
        for every tag-scoped/status-scoped listing).
        """
        closed_engaged = (
            closed_after is not None
            or closed_before is not None
            or closed_values is not None
        )
        filters: dict[str, Any] = {"exclude_tags": exclude_tags} if exclude_tags else {}
        if closed_engaged:
            filters["closed_after"] = closed_after
            filters["closed_before"] = closed_before
            filters["closed_values"] = closed_values
        # The ref-id channels carry dispatch-resolved scopes (under=,
        # cited=) — the announced "restricted to N descendants" note is
        # a lie without them on the SQL (gr568264: under= + tags=
        # without q= listed the whole corpus).
        if include_ref_ids is not None:
            filters["include_ref_ids"] = include_ref_ids
        if exclude_ref_ids:
            filters["exclude_ref_ids"] = exclude_ref_ids
        dated = created_after is not None or created_before is not None
        if dated:
            filters["created_after"] = created_after
            filters["created_before"] = created_before
        # A closed-window listing reads newest-closed first — the
        # question it answers is "what closed when" (gr592737).
        order_key = "closed_desc" if closed_engaged else self._order_key_for_sort(sort)
        refs = self.store.list_refs(
            kind=self.kind,
            tags=tags,
            limit=page_size,
            offset=offset,
            order_by=order_key,
            id_min=id_min,
            id_max=id_max,
            **filters,
        )
        # Total tagged population (list_refs caps at page_size) so the
        # header can flag pagination the same way the ranked path does,
        # and so a beyond-the-end page can say "still N total" rather
        # than misreporting an empty tag set.
        total = self.store.count_refs(
            kind=self.kind, tags=tags, id_min=id_min, id_max=id_max, **filters
        )
        if (
            exclude_tags
            and include_ref_ids is None
            and not exclude_ref_ids
            and (label := _hidden_excluded_label(self.kind, exclude_tags)) is not None
        ):
            hidden = (
                self.store.count_refs(
                    kind=self.kind,
                    tags=tags,
                    created_after=created_after,
                    created_before=created_before,
                )
                - total
            )
            note = (
                note + f"\n{hidden} {label} entries hidden; status='*' to include"
            ).strip()
        tag_clause = f" tagged {tags}" if tags else ""
        window_note = ""
        if closed_after is not None or closed_before is not None:
            lo = closed_after.strftime("%Y-%m-%dT%H:%M:%SZ") if closed_after else "…"
            hi = closed_before.strftime("%Y-%m-%dT%H:%M:%SZ") if closed_before else "…"
            window_note = f" closed in [{lo}, {hi})"
        if dated:
            lo = created_after.strftime("%Y-%m-%dT%H:%M:%SZ") if created_after else "…"
            hi = (
                created_before.strftime("%Y-%m-%dT%H:%M:%SZ") if created_before else "…"
            )
            window_note += f" created in [{lo}, {hi})"
        if not refs:
            if page > 1 and total > 0:
                # Past the last page — total is still positive, so this
                # is an empty window, not "nothing tagged this way".
                pages_all = -(-total // page_size) if page_size > 0 else 1
                body = (
                    f"page {page}: no {self._sense()} entries{tag_clause} "
                    f"— {total} total in {pages_all} page(s)"
                )
                if note:
                    body += f"\n{note}"
                return Response(body=body, result_count=0)
            body = f"no {self._sense()} entries{tag_clause}{window_note}"
            if note:
                body += f"\n{note}"
            nav = [
                (
                    f"{render_verb('get', self.kind, id='/recent')}",
                    f"recent {self._sense()} entries (no tag filter)",
                )
            ]
            # gr676981: a positive ``PRIO:*`` pin can never match — writes
            # translate to ``refs.prio`` and strip from the tag set — so an
            # empty listing drops it from the suggested filter and names the
            # real door, the column sort, keeping the other tags as scope.
            prio_pin = self.kind in _BROWSE_SORT_KINDS and any(
                t.startswith("PRIO:") for t in tags
            )
            kept = [
                t for t in tags if not (prio_pin and t.startswith(("PRIO:", "!PRIO:")))
            ]
            # ``tags`` arrives normalized — the suggestions replay
            # caller spellings only (:func:`tag_filter_echo`;
            # ``~``/``=OPEN:`` emissions don't parse back, gr802627
            # review).
            kept_echo = [tag_filter_echo(t) for t in kept]
            if kept_echo:
                nav.append(
                    (
                        f"{render_verb('search', self.kind, q='topic', tags=kept_echo)}",
                        "start a fresh ranked search with the remaining tags"
                        if prio_pin
                        else "rank within the tagged set",
                    )
                )
            if prio_pin:
                nav.append(
                    (
                        f"{
                            render_verb(
                                'search',
                                self.kind,
                                tags=kept_echo or None,
                                sort='prio',
                            )
                        }",
                        "PRIO: writes set the prio column. Start a fresh browse "
                        "with default scope and any remaining tags, sorted by "
                        "prio (lower = hotter).",
                    )
                )
            body += render_next_section(nav)
            return Response(body=body, result_count=0)
        shown = len(refs)
        pages = -(-total // page_size) if page_size > 0 else 1
        if page > 1:
            # "N of K" alone doesn't say *which* N once page > 1 — show
            # the actual row window so the header can't be misread as
            # always starting from row 1 (the bug behind gr204291).
            first_row = offset + 1
            last_row = offset + shown
            count_frag = f"rows {first_row}-{last_row} of {total}"
        elif total > shown:
            count_frag = f"{shown} of {total}"
        else:
            count_frag = f"{shown}"
        header = (
            f"# {count_frag} {self._sense()} entr"
            f"{'y' if total == 1 else 'ies'}{tag_clause}{window_note} "
            f"(by {'closed' if order_key.startswith('closed_') else sort})"
        )
        parts = [header]
        # The age summary reads the *open* queue — on a closure listing
        # it would count the unfiltered tag set and name rows outside
        # the window (gr592737).
        if (
            not closed_engaged
            and not dated
            and (
                summary := self._list_summary(
                    tags,
                    exclude_tags=exclude_tags,
                    total=total,
                    past_page=total - offset - shown,
                    id_min=id_min,
                    id_max=id_max,
                    include_ref_ids=include_ref_ids,
                    exclude_ref_ids=exclude_ref_ids,
                )
            )
        ):
            parts.append(summary)
        if (
            total > offset + shown
            and not dated
            and (
                facets := self._facet_line(
                    tags,
                    exclude_tags=exclude_tags,
                    id_min=id_min,
                    id_max=id_max,
                    include_ref_ids=include_ref_ids,
                    exclude_ref_ids=exclude_ref_ids,
                    closed_after=closed_after,
                    closed_before=closed_before,
                    closed_values=closed_values,
                )
            )
        ):
            parts.append(facets)
        if note:
            parts.append(note)
        parts.append(
            self._id_lines(
                refs, titles=compact == "list", row_tag_prefixes=row_tag_prefixes
            )
            if compact
            else self._render_hits_table(refs, row_tag_prefixes=row_tag_prefixes)
        )
        if pages > 1:
            # Name the total and the page count so a short page can't be
            # mistaken for the end of the list (gr497175).
            line = f"page {page} of {pages} · {total} total"
            if page >= pages:
                line += " · last page"
            elif more_call:
                line += f"\nnext page: {more_call.format(next=page + 1)}"
            else:
                line += (
                    " · narrow with tags=/status=, or bound the range with "
                    '"id_min": "<N>", "id_max": "<M>"'
                )
            parts.append(line)
        return Response(
            body="\n".join(parts),
            result_count=len(refs),
            result_ids=[int(r.id) for r in refs],
        )

    def _list_summary(
        self,
        tags: list[str],
        *,
        exclude_tags: list[str] | None,
        total: int,
        past_page: int,
        id_min: int | None = None,
        id_max: int | None = None,
        include_ref_ids: list[int] | None = None,
        exclude_ref_ids: list[int] | None = None,
    ) -> str:
        """Optional per-kind line under a queryless list's header.

        Called with the list's filter set, its total and the rows past
        this page. Gripe uses it for the open-set age readout. Returns ""
        for no line (the default).
        """
        return ""

    def _facet_line(
        self,
        tags: list[str],
        *,
        exclude_tags: list[str] | None,
        id_min: int | None,
        id_max: int | None,
        include_ref_ids: list[int] | None,
        exclude_ref_ids: list[int] | None,
        q: str | None = None,
        closed_after: datetime | None = None,
        closed_before: datetime | None = None,
        closed_values: list[str] | None = None,
    ) -> str:
        """``clusters: a 12 · b 7 · … +3 groups (5) · (none) 40 — narrow: tags=[…, 'a']``.

        Names the :attr:`facet_axis` groups (the :attr:`facet_meta_key`
        meta values, or the :attr:`facet_closed_axis` closed-namespace
        labels) of the *whole* filtered set,
        biggest first, until they cover :data:`FACET_LINE_COVERAGE` of it
        or :data:`FACET_LINE_MAX_GROUPS` groups — the next narrowing call
        is one paste instead of a ``view='count'`` round trip. Empty when
        the kind sets no axis or no member carries a tag on it. Open-axis
        groups can overlap (a ref with two tags counts in both), so the
        coverage is an upper bound. ``q=`` (ranked search) narrows the
        count with the same WHERE as ``view='count'``, so the groups
        describe the ranked set rather than the tag set."""
        axis = self.facet_axis
        meta_key = self.facet_meta_key
        if meta_key is not None:
            facet: tuple[str, str] = ("meta", meta_key)
            axis_label = meta_key
            header = f"{axis_label}s"
        elif self.facet_closed_axis is not None:
            facet = ("axis", self.facet_closed_axis)
            # Closed namespaces don't pluralise by rule (STATUS → status,
            # not "statuss"), so the header keeps the namespace lowercase.
            axis_label = self.facet_closed_axis.lower()
            header = axis_label
        else:
            if axis is None:
                return ""
            facet = ("open_axis", axis)
            axis_label = axis
            header = f"{axis_label}s"
        total, groups = self.store.count_refs_facets(
            kind=self.kind,
            tags=tags,
            exclude_tags=exclude_tags,
            q=q,
            q_in_chunks=self.search_body_chunks,
            q_card_kinds=self.search_card_kinds,
            facets=[facet],
            group_limit=_COUNT_GROUP_LIMIT,
            id_min=id_min,
            id_max=id_max,
            include_ref_ids=include_ref_ids,
            exclude_ref_ids=exclude_ref_ids,
            closed_after=closed_after,
            closed_before=closed_before,
            closed_values=closed_values,
        )
        named = [(v[0], n) for v, n, _span in groups if v[0] is not None]
        if not named or total <= 0:
            return ""
        cells: list[str] = []
        covered = 0
        for name, n in named:
            if len(cells) >= FACET_LINE_MAX_GROUPS or covered >= (
                FACET_LINE_COVERAGE * total
            ):
                break
            cells.append(f"{name} {n}")
            covered += n
        hidden = named[len(cells) :]
        if hidden:
            cells.append(f"… +{len(hidden)} groups ({sum(n for _name, n in hidden)})")
        if loose := sum(n for v, n, _span in groups if v[0] is None):
            cells.append(f"(no {axis_label}) {loose}")
        if meta_key is not None:
            # The narrowing door is args={key: value} (meta facets never
            # ride tags=); every live constraint of this list's count
            # replays so the pasted call narrows the same result set:
            # q=, tags= (resolved exclusions folded in as ``!`` entries,
            # as the count view's next: call does), the id range and
            # the ref-id include/exclude channels.
            replay_tags = [
                # ``tags`` arrives normalized — caller spellings only
                # replay (:func:`tag_filter_echo`, gr802627 review).
                *(tag_filter_echo(t) for t in tags),
                *(f"!{t}" for t in exclude_tags or []),
            ]
            narrow_args: dict[str, Any] = {}
            if id_min is not None:
                narrow_args["id_min"] = id_min
            if id_max is not None:
                narrow_args["id_max"] = id_max
            if include_ref_ids:
                narrow_args["include_ref_ids"] = sorted(
                    {int(i) for i in include_ref_ids}
                )
            if exclude_ref_ids:
                narrow_args["exclude_ref_ids"] = sorted(
                    {int(i) for i in exclude_ref_ids}
                )
            narrow_args[meta_key] = named[0][0]
            narrow = render_verb(
                "search",
                self.kind,
                q=q if q and q.strip() else None,
                tags=replay_tags or None,
                args=narrow_args,
            )
        else:
            narrow = f"tags={[*(tag_filter_echo(t) for t in tags), named[0][0]]!r}"
        return f"{header}: {' · '.join(cells)} — narrow: {narrow}"

    def _list_row_marks(self, refs: list[Ref]) -> dict[int, str]:
        """Optional per-kind warning mark for a list/search row.

        ``{ref_id: short text}``; when non-empty the hits table gains a
        ``stale`` column carrying the mark (gripe: ``unpicked Nd`` for a
        gripe nobody picked up, gr520909). Default: no marks, no column.
        """
        return {}

    def _list_by_link(
        self,
        link: str,
        *,
        page_size: int,
        note: str = "",
        offset: int = 0,
        page: int = 1,
        exclude_tags: list[str] | None = None,
        compact: str | None = None,
        include_ref_ids: list[int] | None = None,
        exclude_ref_ids: list[int] | None = None,
        row_tag_prefixes: tuple[str, ...] | None = None,
    ) -> Response:
        """Recency-ordered list of ``self.kind`` refs linked to ``link``.

        Reached when ``search(kind=K, link='<kind>:<id>')`` is called
        without ``q=``/``tags=`` — e.g. "what jobs have run on this
        gripe?" (``search(kind='job', link='gripe:42')``, gr311342).
        ``link=`` resolves to one exact ref (via :func:`parse_link_target`,
        the same resolver ``put(link=...)``/``link(target=...)`` use), so
        unlike a free-text ``q=`` it's already a complete filter with
        nothing left to rank — mirrors :meth:`_list_by_tags`'s "recency,
        no ranking" shape for the same reason.

        Direction-agnostic (either side of the edge, most-recently-updated
        first): the caller asking "what jobs touched this gripe" doesn't
        know or care which side of the edge the job row landed on.

        Pages via :meth:`Store.linked_refs_page`/:meth:`count_linked_refs`
        — a true DB-level LIMIT/OFFSET (mirrors :meth:`_list_by_tags`'s
        ``list_refs``/``count_refs`` pair), so a heavily-linked target (a
        long-lived quest/gripe can carry thousands of edges) doesn't pull
        every edge plus every endpoint ref onto the request thread before
        slicing to a page — the same hang class gr311344 fixed for a bare
        ``get()``.
        """
        link = canonical_python_target(link, hub=self.hub)
        target = parse_link_target(link, store=self.store)
        label = handle_registry.try_format(target.kind, target.ref_id) or link
        page_rows = self.store.linked_refs_page(
            target.ref_id,
            kind=self.kind,
            direction="both",
            limit=page_size,
            offset=offset,
            exclude_tags=exclude_tags,
            include_ref_ids=include_ref_ids,
            exclude_ref_ids=exclude_ref_ids,
        )
        total = self.store.count_linked_refs(
            target.ref_id,
            kind=self.kind,
            direction="both",
            exclude_tags=exclude_tags,
            include_ref_ids=include_ref_ids,
            exclude_ref_ids=exclude_ref_ids,
        )
        if not page_rows:
            if page > 1 and total > 0:
                body = (
                    f"page {page}: no {self._sense()} entries linked to {label} "
                    f"— {total} total"
                )
                if note:
                    body += f"\n{note}"
                return Response(body=body, result_count=0)
            body = f"no {self._sense()} entries linked to {label}"
            if note:
                body += f"\n{note}"
            body += render_next_section(
                [
                    (
                        f"{render_verb('get', target.kind, id=label)}",
                        "check what IS linked to it",
                    ),
                ]
            )
            return Response(body=body, result_count=0)
        shown = len(page_rows)
        if page > 1:
            first_row = offset + 1
            last_row = offset + shown
            count_frag = f"rows {first_row}-{last_row} of {total}"
        elif total > shown:
            count_frag = f"{shown} of {total}"
        else:
            count_frag = f"{shown}"
        header = (
            f"# {count_frag} {self._sense()} entr"
            f"{'y' if total == 1 else 'ies'} linked to {label} "
            f"(by recency)"
        )
        parts = [header]
        if note:
            parts.append(note)
        parts.append(
            self._id_lines(
                page_rows, titles=compact == "list", row_tag_prefixes=row_tag_prefixes
            )
            if compact
            else self._render_hits_table(page_rows, row_tag_prefixes=row_tag_prefixes)
        )
        return Response(
            body="\n".join(parts),
            result_count=len(page_rows),
            result_ids=[int(r.id) for r in page_rows],
        )

    def _axis_in_use(self, prefix: str) -> bool:
        """gr504808: an UPPERCASE axis the ``tags`` table carries is a
        valid filter even unregistered — reads accept what the data has;
        writes stay strict via ``Tag.parse_strict``."""
        return prefix in self.store.tag_namespaces()

    #: ``_title_match_pointer`` probe cap: the title tsvector is computed
    #: inline (indexed since migration 0255 — ~1.6 s unfenced before it),
    #: so the hint gets a small slice of the search budget and drops
    #: silently past it.
    _TITLE_POINTER_TIMEOUT_MS: ClassVar[int] = 250

    def _title_match_pointer(
        self,
        q: str,
        *,
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        limit: int = 5,
    ) -> str | None:
        """The "it exists under another kind" line for an empty search.

        gr513663: a ``search(kind='memory', q='marine cloud brightening')``
        that comes up empty should point at the quest/todo whose *title*
        matches, not read as "nothing anywhere". Costs one
        ``search_refs_lexical`` probe capped at
        ``_TITLE_POINTER_TIMEOUT_MS`` (the title tsvector is inline —
        indexed since migration 0255 — so it stays cheap-or-nothing) and
        only fires
        on the empty path, so hit pages pay nothing. The probe is
        restricted to the kinds the cross-kind search surfaces
        (``supports_search_hits``) and carries the same
        speculative/wiki/refuted fences ``search_chunks`` applies, so
        agentlog/email/conv/message-class rows never appear. The caller's
        tag and ref-id filters apply too, so the pointer can't name a ref
        the search itself was forbidden to show. A timeout or probe
        failure is a hint going missing, never a broken search.
        """
        eligible: list[str] | None = None
        hub_kinds = getattr(self.hub, "kinds", None) if self.hub else None
        if hub_kinds:
            eligible = sorted(
                k
                for k in hub_kinds
                if (h := self.hub.handler_for(k)) is not None
                and h.spec.supports_search
                and h.spec.supports_search_hits
            )
            if not eligible:
                return None
        try:
            rows = self.store.search_refs_lexical(
                q=q,
                kinds=eligible,
                tags=tags,
                exclude_tags=exclude_tags,
                limit=limit * 2,
                timeout_ms=self._TITLE_POINTER_TIMEOUT_MS,
                fence=True,
            )
        except QueryCanceled:
            log.info("title-match pointer probe timed out for %r; omitted", q)
            return None
        except Exception:
            log.exception("title-match pointer probe failed for %r", q)
            return None
        refs = [r for r, _rank in rows]
        if exclude_ref_ids:
            drop = set(exclude_ref_ids)
            refs = [r for r in refs if r.id not in drop]
        if include_ref_ids is not None:
            keep = set(include_ref_ids)
            refs = [r for r in refs if r.id in keep]
        if any(r.kind == "profile" for r in refs):
            # owner-private rows (gr490266), same guard as the tags-only
            # cross-kind sweep.
            from precis import profiles

            login = profiles.acting_login(self.store)
            refs = [r for r in refs if profiles.visible_to(r, login)]
        refs = refs[:limit]
        if not refs:
            return None
        parts = []
        for r in refs:
            handle = (
                handle_registry.try_format(r.kind, r.id, chunk=False)
                or f"{r.kind}:{r.id}"
            )
            title = " ".join((r.title or "").split())
            if len(title) > 60:
                title = title[:59].rstrip() + "…"
            parts.append(f"{handle} {title}".rstrip())
        return "title-matched refs across kinds: " + "; ".join(parts)

    # ── search_hits: structured form for cross-kind merge ──────────

    def search_hits(  # type: ignore[override]
        self,
        *,
        q: str,
        tags: list[str] | None = None,
        page_size: int = 10,
        mode: str | None = None,
        # dispatch-injected — see the identically-named kwargs on
        # :meth:`search`. Declared explicitly (not swallowed by ``**_kw``)
        # so the cross-kind fan-out never silently drops the filter for
        # kinds built on this base (read-for-question loop, slice 4 —
        # previously the known-hazard case: ``search_hits`` calls bypass
        # the ``_invoke_handler`` strictness gate entirely).
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        query_vec: list[float] | None = None,
        tag_prefixes: Any = ...,
        **_kw: Any,
    ) -> list[SearchHit]:
        """Ref-level hybrid search returned as ``SearchHit``s.

        Numeric-ref kinds return one row per ref — bodies tend to be short
        enough that ref granularity is right for the cross-kind merge. Kinds
        whose prose lives in chunks opt in via ``search_body_chunks`` and get
        the ref-grouped chunk-level shape from :meth:`_body_search_hits`.

        Goes through the fused path (2026-08-22) so the cross-kind fan-out
        gets the same recall as a single-kind search — otherwise a query that
        worked against ``kind='memory'`` would silently find nothing in the
        same corpus when fanned out.

        ``mode=`` (gr340057) was previously falling into ``**_kw`` and
        vanishing — a cross-kind ``search(mode='semantic')`` still ran the
        default hybrid stream for every kind built on this base. Declared
        explicitly and forwarded into both branches, mirroring
        ``PaperHandler.search_hits``.

        ``query_vec=`` is the dispatcher's once-per-call query embedding
        (gr519679); swallowed by ``**_kw`` before, it left every kind on
        this path paying its own remote ``embed_one`` inside the
        deadline-bounded fan-out.
        """
        row_tag_prefixes = self._parse_tag_prefixes(tag_prefixes)
        if not (q and q.strip()):
            return []
        if self.search_body_chunks:
            return self._body_search_hits(
                row_tag_prefixes=row_tag_prefixes,
                q=q,
                tags=tags,
                page_size=page_size,
                mode=mode,
                exclude_ref_ids=exclude_ref_ids,
                include_ref_ids=include_ref_ids,
                query_vec=query_vec,
            )
        normalized_tags = Tag.normalize_filter(
            tags, kind=self.kind, axis_in_use=self._axis_in_use
        )
        refs = fused_ref_hits(
            self.store,
            getattr(self.hub, "embedder", None),
            q=q,
            kind=self.kind,
            tags=normalized_tags,
            limit=page_size,
            mode=mode,
            exclude_ref_ids=exclude_ref_ids,
            include_ref_ids=include_ref_ids,
            card_kinds=self.search_card_kinds,
            query_vec=query_vec,
            # Sparse todo and quest bodies cannot rescue a title-AND miss.
            retry_title_disjunction=self.kind in {"todo", "quest"},
        )
        # Salience bump (card chunks); no-op for cardless kinds / dreamer.
        self.store.chunks.bump_salience(
            self.store.chunks.card_chunk_ids([r.id for r in refs])
        )
        # Synthesised descending ranks: the fused order *is* the ranking, and
        # SearchHit.score is documented as intra-stream ordering only — the
        # cross-kind merge fuses on rank position, not on this number.
        pairs: list[tuple[Any, float]] = [
            (ref, float(len(refs) - i)) for i, ref in enumerate(refs)
        ]
        hits = ref_hits_to_search_hits(pairs, kind=self.kind)
        chip_map = tag_chips.chips_bulk(
            self.store,
            {int(ref.id): self.kind for ref in refs},
            keep=row_tag_prefixes
            if row_tag_prefixes is not None
            else self.list_row_tag_prefixes,
        )
        if not chip_map:
            return hits
        return [
            dataclasses.replace(hit, tags=chip_map.get(hit.ref_id or -1, ""))
            for hit in hits
        ]

    # ── shared body-chunk search (opt-in via search_body_chunks) ────

    @staticmethod
    def _snippet(text: str, *, max_chars: int = 200) -> str:
        """Trim a chunk's text for inline display in search results."""
        flat = " ".join((text or "").split())
        if len(flat) <= max_chars:
            return flat
        return flat[:max_chars].rstrip() + "…"

    def _best_body_hits(
        self,
        q: str,
        tags: list[str] | None,
        page_size: int,
        page: int = 1,
        mode: str | None = None,
        exclude_tags: list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        semantic_exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        chunk_scope: str | None = None,
        hard_cut: bool = False,
        query_vec: list[float] | None = None,
        rerank: bool = False,
        lexical_info_out: dict[str, bool] | None = None,
        include_speculative: bool = False,
    ) -> tuple[
        list[tuple[Any, Ref, float]],
        int,
        dict[int, tuple[float | None, bool]],
    ]:
        """Best-ranked chunk per ref for a hybrid body-chunk query.

        Hybrid (lexical + semantic RRF) since 2026-08-22 — this was
        ``search_chunks_lexical``, so ``memory`` and ``gripe`` searched 9.8k
        embedded chunks with a pure term-AND and no semantic recall. The
        vectors were already there; nothing queried them.

        Over-fetches ~5× ``page_size`` so a ref with several matching
        chunks still leaves room for distinct refs, dedupes to the
        best-rank chunk per ref, and returns ``(ordered_hits, total)``
        where ``total`` is the distinct-ref match count.

        ``total`` comes from an exact ``COUNT(DISTINCT ref_id)`` query,
        **not** ``len(best_by_ref)`` — the over-fetch caps at chunk
        granularity, so one ref with many matching chunks (e.g. a
        long gripe comment thread) can crowd other matching refs out of
        the pool and make the in-pool distinct count an undercount. An
        approximate ``total`` would mislead the "N of K" headline and,
        worse, the tag-truncation cue that compares it against the full
        tagged population.

        ``page`` (1-based) windows the ref-deduped, rank-sorted list —
        applied *after* dedup rather than as a DB-level ``offset=`` on
        the raw chunk query, since an offset there wouldn't line up
        with ref boundaries once several chunks per ref collapse to
        one. The over-fetch pool grows with ``page`` so later pages
        still have enough distinct refs to dedupe from.

        ``mode=`` (gr340057) goes through ``search_chunks``, the same
        mode-dispatched entry point ``PaperHandler`` uses — ``'lexical'``
        skips the embed and runs FTS only, ``'semantic'`` is a true
        semantic-only cut floored at ``SEMANTIC_DISTANCE_FLOOR`` (no
        lexical leg at all), and the default/``'hybrid'`` falls through to
        the same ``search_chunks_fused`` call this used before the fix.

        ``hard_cut`` applies the shared query-relative gap/corpus boundary:
        weak uncorroborated hits are dropped outright. It is the
        policy for the paths no human reads (``view='index'`` recall,
        the cross-kind ``search_hits`` stream), where a fold tail and
        its hint would be dead weight.

        Returns ``(ordered, total, fold_info)`` where ``fold_info`` maps
        each returned chunk id to ``(sem_distance, corroborated)`` —
        ``sem_distance`` is ``None`` when the semantic leg never saw the
        hit. The map is populated when ``hard_cut`` is off; machine paths
        apply the same policy inside the store, before pagination.

        ``rerank`` hands the deduped fused pool to :meth:`_rerank_fused`
        before the page window — only on a :attr:`fused_rerank` kind, in
        hybrid mode with a query vector; the rendered search and memory
        ``view='index'`` set it, the cross-kind stream does not. It also
        populates ``fold_info``.
        """
        # ``chunk_scope`` narrows which chunks may match: 'title' = only the
        # opted-in header card, 'body' = never the card, None = both.
        card_kinds = None if chunk_scope == "body" else self.search_card_kinds
        chunk_kinds = (
            list(card_kinds) if chunk_scope == "title" and card_kinds else None
        )
        fold_info: dict[int, tuple[float | None, bool]] = {}
        if query_vec is None:
            query_vec = query_vec_for(getattr(self.hub, "embedder", None), q, mode)
        # Only the fused leg carries an RRF score and per-row fold metadata
        # a re-rank can read; lexical, semantic and the no-embedder
        # fallback keep their store order.
        rerank = (
            rerank
            and self.fused_rerank
            and query_vec is not None
            and (mode or "hybrid").strip().lower() == "hybrid"
        )
        raw = self.store.chunks.search_chunks(
            q=q,
            query_vec=query_vec,
            mode=mode,
            kind=self.kind,
            tags=tags,
            limit=page_size * 5 * max(1, page),
            max_distance=SEMANTIC_DISTANCE_FLOOR,
            semantic_only_cut=hard_cut,
            exclude_tags=exclude_tags,
            exclude_ref_ids=exclude_ref_ids,
            semantic_exclude_ref_ids=semantic_exclude_ref_ids,
            include_ref_ids=include_ref_ids,
            card_kinds=card_kinds,
            chunk_kinds=chunk_kinds,
            fold_info_out=fold_info if rerank or not hard_cut else None,
            include_speculative=include_speculative,
        )
        # ``raw`` is most-relevant first in every mode; the score's direction
        # is not (semantic is a distance), so keep each ref's first block and
        # the returned order rather than re-sorting by score.
        best_by_ref: dict[int, tuple[Any, Ref, float]] = {}
        for block, ref, rank in raw:
            representative, _ref, _rank = best_by_ref.setdefault(
                ref.id, (block, ref, rank)
            )
            if rerank and block.id != representative.id:
                # Rescue ranks refs, not chunks: the best fused chunk can
                # be a lexical match while a sibling is semantic rank one.
                # Keep that sibling's evidence through deduplication.
                distance, corroborated = fold_info.get(block.id, (None, False))
                previous, prev_corrob = fold_info.get(representative.id, (None, False))
                distances = [d for d in (previous, distance) if d is not None]
                fold_info[representative.id] = (
                    min(distances) if distances else None,
                    prev_corrob or corroborated,
                )
        pool = list(best_by_ref.values())
        extra = 0
        if rerank:
            pool, extra = self._rerank_fused(pool, fold_info, k=page_size)
        for fused_rank, (block, ref, _rank) in enumerate(pool, 1):
            search_trace.observe(
                search_trace.ref_handle(ref, block), fused_rank=fused_rank, cut="page"
            )
        # ``extra`` rows the re-rank appended past ``page_size`` widen the
        # first page and shift every later window by the same count.
        window_start = max(0, (page - 1) * page_size) + (extra if page > 1 else 0)
        window_end = window_start + page_size + (extra if page <= 1 else 0)
        ordered = pool[window_start:window_end]
        search_trace.page(
            [search_trace.ref_handle(ref, block) for block, ref, _ in ordered]
        )
        # The count is lexical-only while the hits are now fused, so a
        # semantic-only match would render "3 of 0 matches". Floor the total
        # at what we actually return. (It stays an undercount when semantic
        # adds refs beyond this page — an exact fused count would mean
        # running the whole fusion again just for a headline.)
        total = max(
            self.store.chunks.count_chunks_lexical(
                q=q,
                kind=self.kind,
                tags=tags,
                distinct_refs=True,
                lexical_info_out=lexical_info_out,
                exclude_tags=exclude_tags,
                exclude_ref_ids=exclude_ref_ids,
                include_ref_ids=include_ref_ids,
                card_kinds=card_kinds,
                chunk_kinds=chunk_kinds,
                include_speculative=include_speculative,
            ),
            len(ordered),
        )
        return ordered, total, fold_info

    def _rerank_fused(
        self,
        pool: list[tuple[Any, Ref, float]],
        fold_info: dict[int, tuple[float | None, bool]],
        *,
        k: int,
    ) -> tuple[list[tuple[Any, Ref, float]], int]:
        """Re-rank the deduped fused pool before the page window; returns
        ``(pool, extra)`` where ``extra`` rows widen the first page past
        ``k``. Default: unchanged. Runs only when :attr:`fused_rerank`."""
        return pool, 0

    def _speculative_hidden(
        self,
        *,
        q: str,
        mode: str | None,
        tags: list[str] | None,
        exclude_tags: list[str] | None,
        exclude_ref_ids: list[int] | None,
        include_ref_ids: list[int] | None,
        chunk_scope: str | None,
        include_speculative: bool,
    ) -> int:
        """Distinct refs the ``DREAM:speculative`` fence hid from a body
        search — the probe behind the "hidden" banner (gr826274).

        0 when the fence already lifted (``include_speculative=True`` or
        the caller named the tag in ``tags=`` — that spelling searches
        *only* speculative refs, so nothing is hidden). The count
        mirrors the literal and verbatim predicates and uses the lexical
        tsquery for ranked modes. Semantic-only hits can escape this
        probe. Fail-soft: a probe error hides the banner.
        """
        if include_speculative or any(is_speculative_tag(t) for t in tags or []):
            return 0
        card_kinds = None if chunk_scope == "body" else self.search_card_kinds
        chunk_kinds = (
            list(card_kinds) if chunk_scope == "title" and card_kinds else None
        )
        m = (mode or "hybrid").strip().lower()

        def _count(include: bool) -> int:
            if m == "literal":
                return self.store.chunks.count_chunks_literal(
                    q=q,
                    kind=self.kind,
                    tags=tags,
                    exclude_tags=exclude_tags,
                    exclude_ref_ids=exclude_ref_ids,
                    include_ref_ids=include_ref_ids,
                    card_kinds=card_kinds,
                    chunk_kinds=chunk_kinds,
                    include_speculative=include,
                )
            if m == "verbatim":
                return self.store.chunks.count_chunks_keywords(
                    terms=q.split(),
                    distinct_refs=True,
                    kind=self.kind,
                    tags=tags,
                    exclude_tags=exclude_tags,
                    exclude_ref_ids=exclude_ref_ids,
                    include_ref_ids=include_ref_ids,
                    card_kinds=card_kinds,
                    chunk_kinds=chunk_kinds,
                    include_speculative=include,
                )
            return self.store.chunks.count_chunks_lexical(
                q=q,
                distinct_refs=True,
                kind=self.kind,
                tags=tags,
                exclude_tags=exclude_tags,
                exclude_ref_ids=exclude_ref_ids,
                include_ref_ids=include_ref_ids,
                card_kinds=card_kinds,
                chunk_kinds=chunk_kinds,
                include_speculative=include,
            )

        try:
            return max(0, _count(True) - _count(False))
        except Exception:
            log.debug("speculative-hidden probe skipped", exc_info=True)
            return 0

    def _search_body_chunks(
        self,
        *,
        q: str,
        tags: list[str] | None,
        page_size: int,
        status_note: str = "",
        page: int = 1,
        mode: str | None = None,
        exclude_tags: list[str] | None = None,
        exclude_ref_ids: list[int] | None = None,
        semantic_exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        chunk_scope: str | None = None,
        compact: str | None = None,
        row_tag_prefixes: tuple[str, ...] | None = None,
        include_speculative: bool = False,
    ) -> Response:
        """Rendered body-chunk search: headline + one block per matching ref.

        A hit whose semantic distance clears the shared gap/corpus threshold
        *and* that no
        lexical leg corroborated is omitted from the default rendered
        results with an explicit count and a refinement hint. Shown hits
        render their semantic distance ``(0.21)`` in place of the opaque
        ``(rank=…)``. Compact views (``view='ids'``/``'list'``) keep the
        complete top-N handle list, so no continuation cursor is needed.
        """
        lexical_info: dict[str, bool] = {}
        hits, total, fold_info = self._best_body_hits(
            q,
            tags,
            page_size,
            page=page,
            mode=mode,
            exclude_tags=exclude_tags,
            exclude_ref_ids=exclude_ref_ids,
            semantic_exclude_ref_ids=semantic_exclude_ref_ids,
            include_ref_ids=include_ref_ids,
            chunk_scope=chunk_scope,
            rerank=True,
            lexical_info_out=lexical_info,
            include_speculative=include_speculative,
        )
        # gr826274: the ``DREAM:speculative`` fence silently drops live
        # references — the exact hits a retired-handle sweep exists to
        # find. When it hid any, name the door (the domain-space
        # footer's contract); the machine paths keep the fence quiet.
        speculative_hidden = self._speculative_hidden(
            q=q,
            mode=mode,
            tags=tags,
            exclude_tags=exclude_tags,
            exclude_ref_ids=exclude_ref_ids,
            include_ref_ids=include_ref_ids,
            chunk_scope=chunk_scope,
            include_speculative=include_speculative,
        )
        hidden_line = (
            f"── {speculative_hidden} speculative entr"
            f"{'y' if speculative_hidden == 1 else 'ies'} hidden by the "
            "DREAM:speculative fence — include with "
            '"include_speculative": true ──'
            if speculative_hidden
            else ""
        )
        if self.heat_salience_on_body_search:
            self.store.chunks.bump_salience(
                self.store.chunks.card_chunk_ids([ref.id for _, ref, _ in hits])
            )
        refinement = (
            "No lexical match contains all query words. Try 1–2 distinctive "
            "words or quote a shorter phrase."
            if lexical_info.get("or_skipped")
            and (mode or "hybrid").strip().lower() in {"hybrid", "lexical"}
            else ""
        )
        if not hits:
            if page > 1 and total > 0:
                # Past the last page — not a "no matches" (total is still
                # positive), just an empty window. Say so rather than
                # implying the search itself came up dry.
                return Response(
                    body=f"page {page}: no {self._sense()} entries — {total} total",
                    result_count=0,
                )
            tag_suffix = f" tagged {tags}" if tags else ""
            body = f"no {self._sense()} entries match {q!r}{tag_suffix}"
            if status_note:
                body += f"\n{status_note}"
            if refinement:
                body += f"\n{refinement}"
            if hidden_line:
                body += f"\n{hidden_line}"
            # Under an explicit ``scope=`` the caller *excluded* the
            # title surface — pointing at a title match would name the
            # exact thing that was scoped out (test_memory's
            # title-vs-body contract).
            if chunk_scope is None:
                pointer = self._title_match_pointer(
                    q,
                    tags=tags,
                    exclude_tags=exclude_tags,
                    exclude_ref_ids=exclude_ref_ids,
                    include_ref_ids=include_ref_ids,
                )
                if pointer:
                    body += f"\n{pointer}"
            nav: list[tuple[str, str]] = [
                (
                    f"{render_verb('search', self.kind, q='broader term')}",
                    "loosen the query",
                )
            ]
            if tags:
                nav.append(
                    (f"{render_verb('search', self.kind, q=q)}", "drop the tag filter")
                )
            nav.append(
                (
                    f"{render_verb('get', self.kind, id='/recent')}",
                    f"list recent {self._sense()} entries",
                )
            )
            body += render_next_section(nav)
            return Response(body=body, result_count=0)
        # Query-relative weak-match fold. ``sem_d is None``
        # (a lex-only hit the semantic leg never scored) can never fold:
        # there is no distance to judge it weak on. Compact views get no
        # fold at all — the enumeration must list every hit.
        fold_distance = (
            semantic_fold_distance(self.kind, (d for d, _ in fold_info.values()))
            if compact is None and (mode or "hybrid").lower() == "hybrid"
            else None
        )
        shown: list[tuple[Any, Ref, float]] = []
        weak: list[tuple[Any, Ref, float]] = []
        for block, ref, rank in hits:
            sem_d, corroborated = fold_info.get(block.id, (None, True))
            if (
                fold_distance is not None
                and sem_d is not None
                and sem_d > fold_distance
                and not corroborated
            ):
                weak.append((block, ref, rank))
                search_trace.observe(
                    search_trace.ref_handle(ref, block),
                    cut="fold" if fixed_floors_enabled() else "gap",
                )
            else:
                shown.append((block, ref, rank))
        search_trace.page(
            [search_trace.ref_handle(ref, block) for block, ref, _ in shown],
            rendered=True,
        )
        # The headline counts what the page actually shows — folded rows
        # are announced by the hint line, not by "N of K".
        lines = [
            format_search_headline(
                n_returned=len(shown),
                total=total,
                noun=f"{self._sense()} match",
                query=q,
            )
        ]
        if status_note:
            lines.append(status_note)
        if refinement:
            lines.append(refinement)
        # ``total`` here is the distinct-ref count matching q AND tags —
        # the q-filtered subset. Flag when the *tagged* population is
        # larger, so a generic q= (e.g. 'open' on STATUS:open) can't
        # silently under-count a triage/inventory sweep.
        trunc = self._tag_truncation_note(
            tags,
            matched_total=total,
            q=q,
            exclude_tags=exclude_tags,
            or_fallback=lexical_info.get("or_fallback", False),
        )
        if trunc:
            lines.append(trunc)
        if total > (page - 1) * page_size + len(shown) and (
            facets := self._facet_line(
                tags or [],
                exclude_tags=exclude_tags,
                id_min=None,
                id_max=None,
                include_ref_ids=include_ref_ids,
                exclude_ref_ids=exclude_ref_ids,
                q=q,
            )
        ):
            lines.append(facets)
        if compact:
            id_lines = self._id_lines(
                [ref for _, ref, _ in shown],
                titles=compact == "list",
                row_tag_prefixes=row_tag_prefixes,
            )
            lines.extend(id_lines.splitlines())
        else:
            chip_map = tag_chips.chips_bulk(
                self.store,
                {int(ref.id): self.kind for _, ref, _ in [*shown, *weak]},
                keep=row_tag_prefixes
                if row_tag_prefixes is not None
                else self.list_row_tag_prefixes,
            )
            sizes = self.store.chunks.body_byte_counts([ref.id for _, ref, _ in shown])

            def _render_hit(block: Any, ref: Ref, rank: float) -> str:
                chips = chip_map.get(int(ref.id), "")
                size = size_cell(sizes.get(int(ref.id), 0))
                sem_d = fold_info.get(block.id, (None, True))[0]
                if fold_enabled(self.kind):
                    return self._render_body_search_hit(
                        ref, block, rank, dist=sem_d, chips=chips, size=size
                    )
                return self._render_body_search_hit(
                    ref, block, rank, chips=chips, size=size
                )

            lines.extend(_render_hit(*hit) for hit in shown)
        if weak:
            lines.append(
                f"── {len(weak)} weak match(es) omitted "
                f"(distance > {fold_distance:.2f}"
                f"{'' if fixed_floors_enabled() else ', gap cut'}); refine q= or use "
                f"view={self.search_ids_view!r} "
                "for the complete top-N handle list ──"
            )
        if hidden_line:
            lines.append(hidden_line)
        if not shown:
            # Every hit on this page folded — replace the "N of K"
            # headline (it would read as a confident result set) with
            # the honest verdict, ahead of the hint.
            lines[0] = f"no strong match for {q!r}"
            return Response(body="\n".join(lines), result_count=0)
        return Response(
            body="\n".join(lines),
            result_count=len(shown),
            result_ids=[int(ref.id) for _, ref, _ in shown],
        )

    def _hit_text(self, ref: Ref, block: Any) -> str:
        """Display text for a best-hit chunk. Default: the chunk itself;
        kinds that opt cards into search override so a card hit still
        renders prose (see ``MemoryHandler._hit_text``)."""
        return str(block.text or "")

    def _render_body_search_hit(
        self,
        ref: Ref,
        block: Any,
        rank: float,
        dist: float | None = None,
        chips: str = "",
        size: str = "",
    ) -> str:
        """One result line for a body-chunk hit.

        Default: ``## <sense> <id>: <title>  (rank=…)`` + snippet.
        Subclasses whose chunks carry structure (e.g. gripe's comment
        timeline) override to add per-chunk context and accept ``dist``
        the same way. With gap folding enabled, the semantic distance
        ``(0.21)`` replaces ``(rank=…)`` — the number the fold cut is
        calibrated on is more informative than an opaque RRF score
        (gr514956). ``dist=None`` under a folding kind (a lex-only hit)
        keeps ``(rank=…)``. ``chips`` carries the ref's pre-rendered tag
        chips (gr520321), appended on the ``##`` line.
        """
        label = f"{self._sense()} {ref.id}"
        title = ref.title or ""
        if title:
            label += f": {title}"
        metric = f"({dist:.2f})" if dist is not None else f"(rank={rank:.2f})"
        suffix = f"  {chips}" if chips else ""
        if size:
            suffix = f"{suffix} · {size}"
        return (
            f"\n## {label}  {metric}{suffix}\n"
            f"{self._snippet(self._hit_text(ref, block))}"
        )

    def _body_search_hits(
        self,
        *,
        q: str,
        tags: list[str] | None,
        page_size: int,
        mode: str | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        query_vec: list[float] | None = None,
        row_tag_prefixes: tuple[str, ...] | None = None,
    ) -> list[SearchHit]:
        """Ref-grouped chunk-level hits as ``SearchHit`` for cross-kind merge.

        Hard-cut, never folded (gr514956): the merge stream is consumed
        by ranking code, not a human — a weak uncorroborated hit past
        the query-relative gap/corpus boundary is dropped, with
        no hint and no cursor tail to drain.
        """
        if not (q and q.strip()):
            return []
        normalized_tags = Tag.normalize_filter(
            tags, kind=self.kind, axis_in_use=self._axis_in_use
        )
        # Resolve the vector here (``_best_body_hits`` reuses it) so the
        # distance flag below knows whether the semantic leg actually ran —
        # gr614312: a single-leg mode='semantic' score is a cosine
        # distance and must be converted to similarity before it becomes
        # a ``SearchHit.score``.
        if query_vec is None:
            query_vec = query_vec_for(getattr(self.hub, "embedder", None), q, mode)
        is_distance = scores_are_distances(mode, query_vec)
        ordered, _, _fold_info = self._best_body_hits(
            q,
            normalized_tags,
            page_size,
            mode=mode,
            exclude_ref_ids=exclude_ref_ids,
            include_ref_ids=include_ref_ids,
            hard_cut=True,
            query_vec=query_vec,
        )
        chip_map = tag_chips.chips_bulk(
            self.store,
            {int(ref.id): self.kind for _, ref, _ in ordered},
            keep=row_tag_prefixes
            if row_tag_prefixes is not None
            else self.list_row_tag_prefixes,
        )
        sizes = self.store.chunks.body_byte_counts([ref.id for _, ref, _ in ordered])
        return [
            SearchHit(
                score=distance_as_similarity(rank) if is_distance else rank,
                kind=self.kind,
                title=ref.title
                or self._snippet(self._hit_text(ref, block), max_chars=80),
                preview=self._snippet(self._hit_text(ref, block)),
                ref_id=ref.id,
                tags=chip_map.get(int(ref.id), ""),
                n_bytes=sizes.get(int(ref.id)),
            )
            for block, ref, rank in ordered
        ]

    # ── put: create-only on numeric-ref kinds ──────────────────────

    def _reject_mutating_put(
        self,
        *,
        id: str | int | None,
        mode: str | None,
        untags: list[str] | None,
        unlink: str | None,
        rel: str | None,
        link: str | None,
        id_note: str | None = None,
    ) -> None:
        """Reject the mutate-an-existing-ref shapes on ``put``.

        ``put`` is create-only on numeric-ref kinds; mutation splits
        across ``tag`` / ``link`` / ``delete``. Shared by the base
        ``put`` and by subclasses that override ``put`` with bespoke
        create logic (citation, finding) so the guard wording stays in
        one place. ``id_note`` appends a kind-specific parenthetical to
        the existing-id rejection (e.g. citation's "write-once").
        """
        if id is not None:
            note = f" ({id_note})" if id_note else ""
            idr = id if isinstance(id, int) else repr(id)
            opts = []
            if self.spec.supports_edit:
                opts.append(
                    f"{render_verb('edit', self.kind, id=idr, mode='replace', text='<new body>')}"
                )
            if self.spec.supports_link:
                opts.append(
                    f"{render_verb('link', self.kind, id=idr, target='kind:slug', rel='related-to')}"
                )
            if self.spec.supports_tag:
                opts.append(f"{render_verb('tag', self.kind, id=idr, add=['...'])}")
            opts.append(f"{render_verb('delete', self.kind, id=idr)}")
            raise BadInput(
                f"put on existing {self._sense()} id={id!r} is not supported{note}",
                next="to mutate it: " + " / ".join(opts),
            )
        if mode is not None:
            raise BadInput(
                f"mode= is not accepted on put for kind={self.kind!r}",
                next=(
                    "put creates a new ref; for delete use "
                    f"{render_verb('delete', self.kind, id='<N>')}"
                ),
            )
        if untags is not None:
            raise BadInput(
                "untags= is not accepted on put",
                next=f"use {render_verb('tag', self.kind, id='<N>', remove=[])}",
            )
        if unlink is not None:
            raise BadInput(
                "unlink= is not accepted on put",
                next=(
                    f"use {render_verb('link', self.kind, id='<N>', target='kind:slug', mode='remove')}"
                ),
            )
        if rel is not None and link is None:
            raise BadInput(
                "rel= requires link= on create",
                next=(
                    f"{render_verb('put', self.kind, text='...', link='pa5', rel='cites')}"
                ),
            )

    def put(
        self,
        *,
        id: str | int | None = None,
        text: str | None = None,
        mode: str | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        link: str | None = None,
        unlink: str | None = None,
        rel: str | None = None,
        auto_refresh_days: int | None = None,
        # Blind-retry dedupe (gr658432): a caller-supplied key stamped on
        # the minted ref's ``meta.idem_key``; a same-kind put carrying the
        # same key returns the existing ref instead of minting a
        # duplicate. See :mod:`precis.utils.idem`.
        idem_key: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Create a new numeric ref.

        Per the seven-verb surface (D6), ``put`` is creation-only on
        numeric-ref kinds. Mutating an existing ref splits across
        dedicated verbs:

        - text body: not exposed (numeric-ref bodies are immutable
          once created — capture the new wording as a fresh ref or
          use ``delete`` + ``put`` to replace).
        - tags:  ``tag(kind, id, add=[...], remove=[...])``
        - links: ``link(kind, id, target=..., mode='add'|'remove', rel=...)``
        - delete: ``delete(kind, id)`` (soft-delete)

        ``id=``, ``mode=``, ``untags=``, ``unlink=`` are all rejected
        with a pointer at the right verb so an agent stuck on the
        old shape gets a sharp recovery hint rather than a silent
        no-op. ``tags=`` / ``link=`` / ``rel=`` are accepted on
        creation as the D3 shortcut.
        """
        self._reject_mutating_put(
            id=id, mode=mode, untags=untags, unlink=unlink, rel=rel, link=link
        )
        # ``put(tags=...)`` and ``put(link=...)`` are the D3 shortcut
        # for the standalone ``tag``/``link`` verbs; if the kind
        # doesn't expose those verbs at all (e.g. gripe — write-only
        # by design) the put-create shortcut must reject too, otherwise
        # the documented "no tags, no links" guarantee from the help
        # skill is silently violated. Broad usability pass 2026-05-30
        # (#4).
        if tags is not None and not self.spec.supports_tag:
            raise BadInput(
                f"tags= is not accepted on put for kind={self.kind!r}",
                next=(
                    f"kind={self.kind!r} does not support tagging; "
                    f"omit tags= or see "
                    f"{render_verb('get', 'skill', id=f'precis-{self.kind}-help')}"
                ),
            )
        if link is not None and not self.spec.supports_link:
            raise BadInput(
                f"link= is not accepted on put for kind={self.kind!r}",
                next=(
                    f"kind={self.kind!r} does not support linking; "
                    f"omit link= or see "
                    f"{render_verb('get', 'skill', id=f'precis-{self.kind}-help')}"
                ),
            )
        create_kw: dict[str, Any] = {}
        if self.accepts_put_meta and _kw.get("meta"):
            create_kw["put_meta"] = _kw["meta"]

        def create() -> Response:
            return self._create(
                text=text,
                tags=tags,
                link=link,
                rel=rel,
                auto_refresh_days=auto_refresh_days,
                **create_kw,
            )

        if idem_key is not None:
            return self._run_idempotent(idem_key, create)
        return create()

    def _run_idempotent(
        self,
        idem_key: str,
        create: Callable[[], Response],
    ) -> Response:
        """Run a create under a caller-supplied ``idem_key``, or return
        the ref an earlier call with the same key already minted
        (gr658432).

        Race-safe the same way ``JobHandler.put`` is: a transaction-scoped
        advisory lock keyed on ``(kind, key)`` serializes concurrent puts,
        so the second caller's lookup sees the first's committed row.
        ``store.atomic()`` pins the whole scope — dedupe check, the
        ``create`` insert (its own ``tx()`` joins as a savepoint) and the
        ``meta.idem_key`` stamp — to one transaction, so nothing commits
        without its key. Kinds whose create path bypasses
        :meth:`_create` (gripe's observation close) route their own
        insert through here. Stateful pre-checks belong INSIDE
        ``create``, not before this call: a same-key retry's own mint is
        exactly the 'duplicate' a uniqueness guard would refuse (taxon's
        ``_mint_checks``, memory's thread guard — gr658432).

        The normalized key is bound on :data:`_PUT_IDEM_KEY` around
        ``create()`` so a kind whose insert can record it inside its own
        write boundary (gripe's ``file_gripe_readonly`` definer,
        migration 0319) stamps it there; the post-hoc ``update_ref``
        runs only when the mint didn't already carry the key — under
        ``agent_ro`` that UPDATE is refused outright, so skipping it is
        what lets a keyed read-only filing land at all.
        """
        idem = normalize_key(idem_key, kind=self.kind)
        with self.store.atomic() as conn:
            conn.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                (idem_lock_key(f"{self.kind}:{idem}"),),
            )
            existing = ref_id_for_key(conn, self.kind, idem)
            if existing is not None:
                handle = (
                    handle_registry.try_format(self.kind, existing) or f"id={existing}"
                )
                return Response(
                    body=(
                        f"existing {self._sense()} {handle} for "
                        f"idem_key={idem!r} (returning that id instead of "
                        "creating a duplicate)"
                    ),
                    ref_id=existing,
                    reused=True,
                )
            with _PUT_IDEM_KEY.bind(idem):
                resp = create()
            if resp.ref_id is None:
                # A create ack that doesn't name its ref leaves the key
                # unstamped and the retry unsafe — rolling the atomic
                # scope back here writes nothing at all.
                raise Internal(
                    f"{render_verb('put', self.kind)} created a ref but reported "
                    "no ref_id — idem_key cannot be recorded; nothing "
                    "was written",
                    next=f"retry without idem_key, or file a gripe on kind={self.kind!r}",
                )
            if not key_on_ref(conn, resp.ref_id, idem):
                self.store.update_ref(
                    resp.ref_id, meta_patch={"idem_key": idem}, conn=conn
                )
            return resp

    # ── seven-verb surface (delegates to the same private helpers) ─

    def delete(  # type: ignore[override]
        self,
        *,
        id: str | int,
        reason: str | None = None,
        dry_run: bool = False,
        **_kw: Any,
    ) -> Response:
        """Soft-delete a numeric ref by id.

        Mirrors the legacy ``put(id=N, mode='delete')`` shape one-
        for-one — same store call, same response wording. The
        seven-verb surface promotes deletion to a first-class verb
        so agents don't have to rummage through ``put`` modes to
        find it.

        ``reason=`` (the gardening idiom ``'merged into meNNN'``) lands
        as a ``deleted`` ``ref_events`` row — the tombstone trail a
        later ``get``'s ``Gone`` reads to point at the survivor
        (gr503546).

        ``dry_run=True`` previews the delete — nothing written — with
        the Dependants block mutation review wants first (gr626866).
        """
        return self._delete(id, reason=reason, dry_run=dry_run)

    def tag(  # type: ignore[override]
        self,
        *,
        id: str | int | list[str | int],
        add: list[str] | None = None,
        remove: list[str] | None = None,
        reason: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Add and/or remove tags on an existing numeric ref.

        Both ``add`` and ``remove`` apply atomically inside one
        transaction. An empty call (no ``add`` / no ``remove``) is
        rejected — the caller almost certainly meant something
        specific and a silent no-op would mask the typo. ``id=[...]``
        (kinds with ``batch_ids`` or ``tag_batch_ids``) applies the same edit to every id in
        one transaction — see :meth:`_tag_batch`.

        ``reason=`` (gr504803) lands as a ``retagged`` ``ref_events``
        row per affected ref — the audit line a mass tag fold (gr504803's
        ~40-tag cleanup) otherwise leaves untracked. Same audit door as
        ``delete``'s ``reason=`` (:meth:`_record_delete_reason`).
        """
        if isinstance(id, list):
            return self._tag_batch(id, add=add, remove=remove, reason=reason, **_kw)
        require_tag_ops(self.kind, add, remove)
        ref_id = self._coerce_id(id)
        # Existence/liveness guard — raises Gone/NotFound for a missing or
        # soft-deleted ref before we touch tag state.
        self._resolve_live_ref(ref_id)
        # Redirect long/whitespace ask-user:/halt: yields into a
        # tag_overflow chunk on the ref *before* parse_strict's whitespace
        # guard fires, so a legitimate prose yield on any kind's generic
        # tag path becomes a space-free see-chunk-N handle rather than
        # being rejected (gripe #39254). No-op (no DB hit) for tags that
        # aren't over-long/whitespaced yields, incl. an already-redirected
        # ``see-chunk-N`` handle (idempotent).
        if add:
            add, _redirected_chunks = redirect_long_tag_values(
                self.store, ref_id=ref_id, tags=add
            )
        # Pre-validate every tag *before* touching the DB so a
        # rejected tag mid-call doesn't leave partial state. Mirrors
        # the contract on ``_create`` / ``_update``.
        parsed_add: list[Tag] = (
            [Tag.parse_strict(s, kind=self.kind) for s in add] if add else []
        )
        parsed_remove: list[Tag] = (
            [Tag.parse_strict(s, kind=self.kind) for s in remove] if remove else []
        )
        # A bare flag that canonicalised to a closed spelling names
        # every stored shape the token can take (gr802627 review):
        # ``unknown`` on a memory stored ``OPEN:unknown`` before it
        # gained a ``MOVE:unknown`` home, so ``remove=['unknown']``
        # must still clear the pre-change row — each group deletes
        # whichever of the closed + legacy OPEN/FLAG forms is present.
        # Explicit ``AXIS:v`` / ``OPEN:v`` spellings stay single-form.
        remove_forms: list[list[Tag]] = (
            [
                (
                    [t, Tag.flag(t.value), Tag.open(t.value)]
                    if t.namespace == "closed" and ":" not in s
                    else [t]
                )
                for s, t in zip(remove, parsed_remove)
            ]
            if remove
            else []
        )
        removed_ok: list[Tag] = []
        removed_noop: list[Tag] = []
        removed_subsumed: list[Tag] = []
        # Snapshot the pre-mutation tag set (gr293293) *before* any add=
        # runs, so a remove_tag() false-negative can be told apart from a
        # genuine no-op. A closed-axis add= (replace_prefix=True) deletes
        # every existing tag in that namespace first — if the matching
        # remove= tag was present here but remove_tag() still reports no
        # row deleted, the add= already cleared it, and the response must
        # say so truthfully rather than "no such tag, unchanged".
        with self.store.tx() as conn:
            if self.kind == "job" and any(
                t.namespace == "closed" and t.prefix == "STATUS"
                for t in (*parsed_add, *parsed_remove)
            ):
                # Check transitions under the same lock used by worker
                # dispositions, including verdicts on memory-parked jobs.
                from precis import jobapi

                if jobapi.on_run():
                    jobapi.hold(conn, ref_id)
                else:
                    jobrow_live_outside.lock_status_tag_job(conn, job_id=ref_id)
            pre_tags = set(self.store.tags_for(ref_id, conn=conn))
            parsed_add = self._guard_tag_add(ref_id, parsed_add, pre_tags)
            displaced = [
                (old, t)
                for t in parsed_add
                if t.namespace == "closed"
                for old in sorted(pre_tags, key=str)
                if old.namespace == "closed" and old.prefix == t.prefix and old != t
            ]
            for t in parsed_add:
                self._write_tag_add(ref_id, t, pre_tags, conn=conn)
            for forms in remove_forms:
                hit = [t for t in forms if self.store.remove_tag(ref_id, t, conn=conn)]
                if hit:
                    removed_ok.extend(hit)
                    continue
                subsumed = next((t for t in forms if t in pre_tags), None)
                if subsumed is not None:
                    removed_subsumed.append(subsumed)
                else:
                    removed_noop.append(forms[0])
            self._after_tag_mutation(ref_id, parsed_add, parsed_remove, conn=conn)
            self._record_tag_reason(ref_id, reason, conn=conn)
        return Response(
            body=_tag_response_body(
                sense=self._sense(),
                ref_id=ref_id,
                added=parsed_add,
                removed_ok=removed_ok,
                removed_noop=removed_noop,
                removed_subsumed=removed_subsumed,
                displaced=displaced,
            )
        )

    def _write_tag_add(
        self, ref_id: int, tag: Tag, pre_tags: set[Tag], *, conn: Any
    ) -> None:
        """Write one added tag inside the tag verb's transaction."""
        self.store.add_tag(
            ref_id,
            tag,
            set_by="agent",
            replace_prefix=(tag.namespace == "closed"),
            conn=conn,
        )

    def _guard_tag_add(
        self, ref_id: int, added: list[Tag], pre_tags: set[Tag]
    ) -> list[Tag]:
        """Subclass hook: refuse or rewrite ``add=`` before any write.

        Runs after parsing, before the transaction, with the ref's current
        tags. Raise ``BadInput`` (naming the fix) to refuse; return the
        list to apply. Default: unchanged.
        """
        return added

    def _after_tag_mutation(
        self,
        ref_id: int,
        added: list[Tag],
        removed: list[Tag],
        *,
        conn: Any,
    ) -> None:
        """Subclass hook run inside the ``tag`` verb's transaction.

        For a kind whose lifecycle pairs a tag with a column (alert:
        ``alert-state`` ↔ ``resolved_at``), override this to keep the
        pair in sync atomically with the tag edit — raising rejects the
        whole edit. Default: no-op.
        """

    def link(  # type: ignore[override]
        self,
        *,
        id: str | int | list[str | int],
        target: str | None = None,
        mode: str = "add",
        rel: str | None = None,
        meta: dict[str, Any] | None = None,
        reason: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Add or remove a link from an existing numeric ref.

        ``mode='add'`` (default) creates the edge; ``mode='remove'``
        deletes it. With ``rel=`` on remove, removes only that
        (target, relation) pair; without ``rel=``, removes every
        link to the target at that selector. ``id=[...]`` (kinds with
        ``batch_ids``) fans one target/rel across every source id in
        one transaction — see :meth:`_link_batch`.

        ``reason=`` is the kwarg spelling of ``meta={'reason': …}``
        (:func:`merge_link_reason`, gr626896; gripe case gr662070).
        Edge meta is per-edge payload, so ``id=[...]`` fan-in refuses it.
        Only kinds with ``link_meta`` take it on this path.
        """
        from precis.utils.link_tag_ops import merge_link_reason

        if not self.link_meta and (meta is not None or reason is not None):
            raise BadInput(
                f"{render_verb('link', self.kind)} does not accept meta=/reason=",
                next="link without meta=/reason= (see precis-link-help)",
            )
        meta = merge_link_reason(meta, reason, mode=mode)
        if isinstance(id, list):
            if meta is not None:
                raise BadInput(
                    "link meta requires a single id",
                    next="link each ref separately with its own meta=/reason=",
                )
            return self._link_batch(id, target=target, mode=mode, rel=rel)
        return self._link(id=id, target=target, mode=mode, rel=rel, meta=meta)

    def _link_batch(
        self, ids: list[Any], *, target: str | None, mode: str, rel: str | None
    ) -> Response:
        """``link(id=[...])``: every listed source to one ``target=``/``rel=``.

        The fan-in shape the call-chain miner counted (gr484233): N refs
        linked to the same target used to take N calls. Runs the per-id
        ``_link`` (all its validation included) inside ``store.atomic()``
        so one bad id rolls the whole call back; replies with one
        summary line. ``meta=`` stays single-id only — edge metadata is
        per-edge payload, not a fan-in shape.
        """
        ref_ids = self._coerce_ids(ids)
        target = require_link_target(self.kind, target)
        validate_link_mode(mode)
        with self.store.atomic():
            for rid in ref_ids:
                try:
                    self._link(id=rid, target=target, mode=mode, rel=rel)
                except PrecisError as exc:
                    handle = handle_registry.try_format(self.kind, rid) or str(rid)
                    exc.cause = (
                        f"{handle}: {exc.cause} — batch of {len(ref_ids)} "
                        "rolled back, nothing applied"
                    )
                    exc.args = (exc.cause,)
                    raise
        past = "linked" if mode == "add" else "unlinked"
        # mode='remove' with no rel= drops every edge to the target —
        # naming a relation in the ack would claim a narrower write.
        rel_bit = f" [{rel or _DEFAULT_RELATION}]" if mode == "add" or rel else ""
        return Response(
            body=(
                f"{past} {len(ref_ids)} {self._sense()} -> {target}"
                f"{rel_bit} in one transaction"
            )
        )

    def _append_then_link(
        self,
        append: Callable[[], Response] | None,
        *,
        id: str | int,
        link: str | None,
        unlink: str | None,
        rel: str | None,
        what: str,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
    ) -> Response:
        """Run ``append`` (a comment / logbook write) plus the ``link=`` /
        ``unlink=`` edge edit and the ``tags=`` / ``untags=`` tag edit in
        ONE transaction; the reply says each thing that happened.

        With no link or tag op this is just ``append()``. The tag edit
        is the kind's own ``tag()`` call, so every guard that verb
        carries (closed-axis STATUS validation, prio sync,
        ``_after_tag_mutation``) applies unchanged — comment-then-close
        is one ``put``, not ``put`` + ``tag`` (gr484232). The writes run
        inside one ``store.atomic()`` unit: a failure on any side rolls
        back the whole call.

        ``append=None`` runs only the edge/tag edits (a forgiven
        ``put(id=N, link=…)`` with no text, :mod:`precis.handlers.gripe`);
        the caller guarantees at least one of them is present.
        """
        has_tag_ops = tags is not None or untags is not None
        if link is None and unlink is None and not has_tag_ops:
            if rel is not None:
                raise BadInput(
                    f"rel= needs link= (or unlink=) when appending a {what}",
                    next=f"{render_verb('put', self.kind, id=id, text='<text>', link='kind:id', rel='...')}",
                )
            assert append is not None, "edges-only call with no edge or tag op"
            return append()
        if link is not None and unlink is not None:
            raise BadInput(
                f"link= and unlink= together are not accepted when appending a {what}",
                next=f"pass one of them, or use {render_verb('link', self.kind, id=id)}",
            )
        extras: list[str] = []
        with self.store.atomic():
            if link is not None:
                extras.append(self._link(id=id, target=link, mode="add", rel=rel).body)
            elif unlink is not None:
                extras.append(
                    self._link(id=id, target=unlink, mode="remove", rel=rel).body
                )
            # Append first: a kind's tag guard may read the new comment
            # (gripe's STATUS:done needs a newest ``resolved:`` comment).
            appended = append() if append is not None else None
            if has_tag_ops:
                # ``tag`` validates add=/remove= itself (an all-empty call
                # raises there, never silently no-ops).
                extras.append(self.tag(id=id, add=tags, remove=untags).body)
        if appended is None:
            return Response(body="\n".join(extras))
        return Response(body=appended.body + "".join(f"\nAlso {b}" for b in extras))

    def _memory_route_changed(self, link_target: Any, stored_rel: str) -> None:
        """Re-audit a memory whose outgoing route edge this link write moved.

        A passive spelling (``cited-by``) written through another kind's
        door stores ``memory -cites-> this``, and removing it moves the
        memory's route set. The memory's own ``link`` door re-derives
        ``AUDIT:missing-route`` itself; this is the same re-audit for the
        cross-kind path (gr688899, review td771291). Fails open.
        """
        from precis.content import stood_down

        if stood_down("memory", "route audit"):
            return
        if self.kind == "memory" or link_target.kind != "memory":
            return
        if stored_rel not in ("cites", "derived-from"):
            return
        try:
            memory = self.hub.handler_for("memory")
            if memory is not None:
                memory.reaudit_route(link_target.ref_id)
        except Exception:
            log.warning("memory route re-audit failed open", exc_info=True)

    def _link(
        self,
        *,
        id: str | int,
        target: str | None,
        mode: str,
        rel: str | None,
        meta: dict[str, Any] | None = None,
    ) -> Response:
        """Body of :meth:`link`. ``meta`` (edge metadata, add-only) is
        reachable from a subclass ``link`` that passes it here, or from
        the base ``link`` on kinds with ``link_meta`` (gripe); every other
        kind's base ``link`` refuses it."""
        target = require_link_target(self.kind, target)
        validate_link_mode(mode)
        ref_id = self._coerce_id(id)
        # Existence/liveness guard — raises Gone/NotFound for a missing or
        # soft-deleted ref before we touch link state.
        self._resolve_live_ref(ref_id)
        # Collect both target-resolution and rel-vocabulary errors so a
        # caller with both wrong gets one round trip's worth of feedback,
        # not two. (MCP broad-pass usability finding #10.)
        target_err: PrecisError | None = None
        rel_err: BadInput | None = None
        link_target = None
        relation = None
        try:
            relation = validate_relation(rel, store=self.store)
        except BadInput as exc:
            rel_err = exc
        try:
            # Mint a lazy part ref only for an add that will go ahead.
            target = canonical_python_target(
                target, hub=self.hub, store=self.store, remove=mode == "remove"
            )
            if mode == "add" and rel_err is None:
                mint_lazy_link_target(target, store=self.store, hub=self.hub)
            elif mode == "remove":
                check_python_alias(target, hub=self.hub)
            link_target = parse_link_target(
                target,
                store=self.store,
                include_retired=mode == "remove",
                source_kind=self.kind,
            )
        except (NotFound, BadInput) as exc:
            target_err = exc
        if target_err is not None and rel_err is not None:
            raise BadInput(
                "link validation failed: "
                f"(target) {target_err.cause}; "
                f"(rel) {rel_err.cause}",
                options=rel_err.options,
                next=[
                    n
                    for n in (
                        target_err.next if isinstance(target_err.next, str) else None,
                        rel_err.next if isinstance(rel_err.next, str) else None,
                    )
                    if n
                ]
                or None,
            )
        if target_err is not None:
            raise target_err
        if rel_err is not None:
            raise rel_err
        # mypy: link_target and relation are guaranteed non-None below.
        assert link_target is not None and relation is not None
        if mode == "add":
            # Relation constraint row + ``disputes`` write-door policy
            # (D1-D4) — shared with ``apply_link_ops`` so the two
            # generic-link doors never drift (docs/backlog/disputes-edge-
            # nonblocking-disagreement.md). ``routed`` is non-None only for
            # the claim-pair ``disputes`` delegation, which already wrote.
            guard_add_link(self.store, ref_id, link_target, relation)
            routed = guard_and_route_contradicts_disputes(
                self.store, ref_id, link_target, relation
            )
            if routed is None:
                written = self.store.add_link_or_propose(
                    src_ref_id=ref_id,
                    dst_ref_id=link_target.ref_id,
                    dst_pos=link_target.pos,
                    relation=relation,
                    meta=meta,
                    merge_meta=meta is not None,
                )
                if isinstance(written, EdgeProposal):
                    # gr723211: a machine-context structural call carrying
                    # its evidence contract files a garden proposal — the
                    # reply is the receipt, not a "linked" lie.
                    filed = "filed" if written.filed else "already pending"
                    return Response(
                        body=(
                            f"proposed {self._sense()} id={ref_id} "
                            f"—{written.relation}→ {target} ({filed} "
                            f"garden proposal review {written.review_id} "
                            "for judge review — do not retry under "
                            "another relation)"
                        )
                    )
            if link_target.kind == "part":
                self._enqueue_part_datasheet(link_target.ref_id)
            if (stored_rel := canonical_relation(relation)) is not None:
                # Stored canonically as the active spelling with the ends
                # swapped (store.add_link); the ack names the row that exists.
                self._memory_route_changed(link_target, stored_rel)
                return Response(
                    body=f"linked {target} {stored_rel} {self._sense()} id={ref_id}"
                )
            return Response(body=f"linked {self._sense()} id={ref_id} → {target}")
        # mode == "remove"
        n_removed = self.store.remove_link(
            src_ref_id=ref_id,
            dst_ref_id=link_target.ref_id,
            dst_pos=link_target.pos,
            relation=relation if rel is not None else None,
        )
        if n_removed and (flipped := canonical_relation(relation)) is not None:
            # A passive spelling removes the stored ``target -route-> this``
            # edge, so the target memory's outgoing route moved. A bare
            # remove (rel=None) deletes this ref's outgoing edges only —
            # the target memory's route set cannot have changed, and a
            # memory caller re-audits itself through its own door (review
            # td771291).
            self._memory_route_changed(link_target, flipped)
        if (stored_rel := canonical_relation(relation)) is not None:
            return Response(
                body=(
                    f"unlinked {target} {stored_rel} {self._sense()} id={ref_id} "
                    f"({n_removed} edge{'s' if n_removed != 1 else ''} removed)"
                )
            )
        return Response(
            body=(
                f"unlinked {self._sense()} id={ref_id} ↛ {target} "
                f"({n_removed} edge{'s' if n_removed != 1 else ''} removed)"
            )
        )

    # ── private CRUD ───────────────────────────────────────────────

    def _create(
        self,
        *,
        text: str | None,
        tags: list[str] | None,
        link: str | None,
        rel: str | None = None,
        auto_refresh_days: int | None = None,
        put_meta: dict[str, Any] | None = None,
    ) -> Response:
        if text is None or not text.strip():
            raise BadInput(
                f"creating a {self._sense()} requires text=",
                next=f"{render_verb('put', self.kind, text='your content')}",
            )
        relation = validate_relation(rel, store=self.store)

        # Pre-validate every tag *before* we touch the DB. The MCP
        # critic flagged a state-drift bug: a put-create that failed
        # tag validation still committed the ref insert, leaving a
        # ghost row behind. Now any BadInput from ``Tag.parse_strict``
        # is raised before ``insert_ref`` runs, so a rejected create
        # writes nothing. (Critic MAJOR #1.)
        all_tag_strs: list[str] = list(self.default_tags_on_create)
        if tags:
            all_tag_strs.extend(tags)

        facts_deferred = 0

        # All validation done — now do every DB write inside a single
        # transaction so the ref + tags + link land atomically. If
        # any of the tag inserts trips a constraint we haven't
        # captured at validation time, the surrounding ``tx()`` will
        # roll back the ref insert too. Tag ``parse_strict`` runs inside
        # the tx (after the ref insert) because the yield redirect below
        # needs the ref id to write its overflow chunk; a rejected tag
        # still writes nothing since the raise rolls the whole tx back.
        initial_meta = self._initial_meta(text, all_tag_strs)
        if put_meta:
            initial_meta = self._merge_put_meta(text, initial_meta, put_meta)
        # A per-worktree server stamps every ref it creates with its tree
        # (``meta.worktree``) so a bad write traces to the code that made
        # it; identity on the shared server (precis.worktree_server). A
        # slice-token call stamps ``meta.slice`` the same way (gr543694).
        initial_meta = worktree_server.stamp_meta(initial_meta) or initial_meta
        initial_meta = slice_tokens.stamp_meta(initial_meta) or initial_meta
        # Resolve the link target *before* the insert, so a bad
        # ``link='paper:doesnotexist'`` doesn't leave a half-created
        # ref in the corpus; the insert + link both happen below. The
        # link verb's checks (lazy target mint, taxon hierarchy rules,
        # the relation's constraint row) run here too: the new node has
        # no ref row yet, so a refusal writes nothing (gr753894).
        target = (
            resolve_add_link(
                self.store,
                None,
                link,
                relation,
                src_kind=self.kind,
                src_meta=initial_meta,
                hub=self.hub,
            )
            if link is not None
            else None
        )
        with self.store.tx() as conn:
            ref = self.store.insert_ref(
                kind=self.kind,
                slug=None,
                title=self._ref_title(text),
                meta=initial_meta,
                auto_refresh_days=auto_refresh_days,
                conn=conn,
            )
            # Redirect long/whitespace ask-user:/halt: yields to a
            # space-free see-chunk-N handle *before* parse_strict's
            # whitespace guard (gripe #39254). On the create connection so
            # the overflow chunk lands atomically with the ref + tags.
            redirected, _redirected_chunks = redirect_long_tag_values(
                self.store, ref_id=ref.id, tags=all_tag_strs, conn=conn
            )
            parsed_tags = [Tag.parse_strict(t, kind=self.kind) for t in redirected]
            for tag in parsed_tags:
                self.store.add_tag(
                    ref.id,
                    tag,
                    set_by="agent",
                    replace_prefix=(tag.namespace == "closed"),
                    conn=conn,
                )
            if target is not None:
                self.store.add_link(
                    src_ref_id=ref.id,
                    dst_ref_id=target.ref_id,
                    dst_pos=target.pos,
                    relation=relation,
                    conn=conn,
                )
            if self.emits_card:
                # Emit the embeddable card in the same tx as the ref
                # insert so the embed worker can vectorize it lazily.
                self.store.chunks.upsert_card_combined(
                    ref.id, self._card_text_for(text, initial_meta), conn=conn
                )
            if self.autolink_mentions:
                facts_deferred = self._sync_mention_links(ref.id, text, conn=conn)
        if target is not None and target.kind == "part":
            self._enqueue_part_datasheet(target.ref_id)
        return self._facts_note(
            self._with_first_line_nudge(self._render_create_ack(ref.id), text),
            facts_deferred,
        )

    def _first_line_nudge(self, text: str | None) -> str | None:
        """A one-line nudge when the body's first line reads as filler.

        Gated on ``firstline_discipline``. Returns ``None`` when the
        flag is off, the text is empty, or the first line already leads
        with substance. See the ``precis-firstline-help`` skill.
        """
        if not self.firstline_discipline or not text or not text.strip():
            return None
        first_line = text.strip().splitlines()[0]
        if _FILLER_FIRST_LINE.match(first_line):
            return (
                "first line reads as a topic, not a conclusion - lead with "
                "what you'd say if asked. "
                'See get {"path": "skill/get", "id": "precis-firstline-help"}.'
            )
        return None

    def _with_first_line_nudge(self, ack: Response, text: str | None) -> Response:
        """Append the first-line nudge to an ack Response, if one fires."""
        nudge = self._first_line_nudge(text)
        if nudge is None:
            return ack
        return dataclasses.replace(ack, body=f"{ack.body}\n\nhint: {nudge}")

    @staticmethod
    def _facts_note(resp: Response, deferred: int) -> Response:
        """Append the ``…more parts linked; their briefs build when
        opened`` line when explicit ``part:C…`` mentions outran this
        write's facts-job cap (the cost policy, gr520243)."""
        if not deferred:
            return resp
        from precis.vendor import datasheets

        return dataclasses.replace(
            resp, body=resp.body + "\n" + datasheets.facts_deferred_note(deferred)
        )

    def _sync_mention_links(
        self,
        ref_id: int,
        text: str,
        *,
        conn: Any,
        replace: bool = False,
        notices_out: list[str] | None = None,
        previous_text: str | None = None,
    ) -> int:
        """Materialise ``related-to`` links to every live ref ``text`` names.

        Resolves the same ``kind:ref`` handles the web References panel
        surfaces and writes a real link per live target, so the note is
        reachable from the *other* side of the graph. Best-effort: a
        resolution failure must never roll back the note write, so the
        whole pass is wrapped and only ever logs.

        ``replace=True`` (the edit path) adds links for new mentions and
        keeps every existing auto-mention edge — an edge whose mention the
        rewrite dropped stays, and the sync's notices name it with the
        explicit ``link(mode='remove')`` call that drops it (gr826807);
        removing a link is never a rewording side effect. The hint fires
        only when ``previous_text`` (the pre-edit prose) named the target
        and ``text`` no longer does — without it the edges are kept
        silently. A kept or still-named edge keeps its row and its stored
        ``asserted_fingerprint`` — only a reviewed re-link may refresh
        that (gr568170). Hand-added ``related-to`` links are left
        untouched. ``notices_out`` collects the sync's notices (the
        keep-hint, unresolved handles) for the caller's ack; without a
        sink they render only through the memory receipt collector.
        Returns how many explicit part mentions deferred past
        this write's facts cap — the caller folds it into its reply note.
        """
        from precis.handlers._memory_link_receipt import MentionSync
        from precis.utils import mentions

        try:
            sync = MentionSync(
                self.store, ref_id, replace_links=replace, previous_text=previous_text
            )
            # Mint the lazy part ref for every C-number the text names so
            # the resolve pass below can see it (the resolver itself never
            # mints — its read-side users stay pure). An uncatalogued
            # C-number mints nothing and stays unlinked. Never on this
            # tx's conn: an uncommitted mint's ``lcsc`` identifier row
            # would block a second ``ensure_part_ref`` probing the same
            # PK on another connection.
            lcscs = mentions.extract_part_lcscs(text)
            mint_part = getattr(self.store, "ensure_part_ref", None)
            if mint_part is not None:
                for lcsc in lcscs:
                    try:
                        mint_part(lcsc)
                    except NotFound:
                        continue
            # Mint the lazy python anchor for every qualname mention the
            # live index resolves, so the resolve pass below can see it
            # (the resolver itself never mints). gr702978.
            hub = getattr(self, "hub", None)
            py_handler = hub.handler_for("python") if hub is not None else None
            mentions.mint_python_mentions(self.store, text, py_handler)
            sync.apply(sync.resolve(text), text=text, conn=conn)
            if notices_out is not None:
                notices_out.extend(sync.notices)
            # Linking a part queues its datasheet pull (gr520243); only
            # an explicit ``part:C…`` mention may also queue the BIG-tier
            # facts read, under the per-write and daily spend caps —
            # ``queue_mentioned_parts`` owns both. Skip when the mint
            # failed (no live part ref). ``hub`` was bound above for the
            # python anchor mint.
            if lcscs and hub is not None and hasattr(self.store, "part_ref_id"):
                from precis.vendor import datasheets

                return datasheets.queue_mentioned_parts(
                    self.store,
                    hub.sibling("job"),
                    lcscs,
                    facts_for=set(mentions.extract_explicit_part_lcscs(text)),
                )
            return 0
        except Exception:
            log.warning(
                "%s: autolink mentions failed for ref %s",
                self.kind,
                ref_id,
                exc_info=True,
            )
            return 0

    def _enqueue_part_datasheet(self, part_ref_id: int) -> None:
        """Queue the datasheet pull+facts pair for a just-linked part —
        the same jobs ``get(kind='part')`` runs, idempotent (gr520243).
        Best-effort: the helper never raises, and a handler without a
        hub (rare — tests) skips the queue."""
        hub = getattr(self, "hub", None)
        if hub is None:
            return
        from precis.vendor import datasheets

        datasheets.queue_pull_facts_for_part_ref(
            self.store, hub.sibling("job"), part_ref_id
        )

    def _resolve_ref_for_delete(self, ref_id: int) -> Ref:
        """The delete verb's live-ref guard, shared by every ``_delete``.

        NotFound names the ref's real kind on a mix-up (ids are one global
        sequence); Gone when it was already soft-deleted.
        """
        try:
            return self._resolve_live_ref(ref_id)
        except NotFound:
            other = self.store.fetch_refs_by_ids([ref_id], include_deleted=False)
            actual = other.get(ref_id)
            if actual is not None and actual.kind != self.kind:
                raise NotFound(
                    f"{self._sense()} id={ref_id} not found - that id is a "
                    f"live {actual.kind!r} ref, nothing was deleted",
                    next=(
                        f"{render_verb('get', actual.kind, id=ref_id)} to inspect it, "
                        f"or {render_verb('search', self.kind, q='...')} for the "
                        "right id"
                    ),
                ) from None
            raise

    def _delete(
        self,
        id: str | int | None,
        *,
        reason: str | None = None,
        dry_run: bool = False,
    ) -> Response:
        if id is None:
            raise BadInput(
                "delete requires id=",
                next=f"{render_verb('delete', self.kind, id='<N>')}",
            )
        ref_id = self._coerce_id(id)
        self._resolve_ref_for_delete(ref_id)
        # Mutation review (gr626866): who relies on this ref — computed
        # before any write so a delete that severs edges still reports
        # what they fed.
        deps = self.store.dependants(ref_id, limit=10)
        from precis.handlers._dependants_view import (
            dependants_block,
            dependants_summary,
        )

        if dry_run:
            return Response(
                body=(
                    f"dry run: would delete {self._sense()} id={ref_id} "
                    "(nothing written)\n\n"
                    + dependants_block(
                        self.store,
                        kind=self.kind,
                        ref_id=ref_id,
                        id_arg=str(ref_id),
                        page=deps,
                    )
                )
            )
        with self.store.tx() as conn:
            self._record_delete_reason(ref_id, reason, conn=conn)
            self.store.retire_ref(ref_id, conn=conn)
        line = dependants_summary(self.store, ref_id=ref_id, page=deps)
        return Response(body=f"deleted {self._sense()} id={ref_id}\n{line}")

    def _record_delete_reason(
        self, ref_id: int, reason: str | None, *, conn: Connection
    ) -> None:
        """The ``reason=`` audit row — one ``deleted`` event naming why,
        in the same transaction as the retire so the tombstone's event
        log always shows its own cause (gr503546)."""
        r = (reason or "").strip()
        if r:
            self.store.append_event(
                ref_id,
                source="agent",
                event="deleted",
                payload={"reason": r},
                conn=conn,
            )

    def _record_tag_reason(
        self, ref_id: int, reason: str | None, *, conn: Connection | None = None
    ) -> None:
        """The tag verb's ``reason=`` audit row (gr504803) — one
        ``retagged`` event naming why, in the tag edit's own transaction
        so the fold and its cause commit together. ``conn`` optional: a
        subclass path that writes outside the base tag tx (todo's
        prio/meta-only early return) records the row right after its own
        write instead."""
        r = (reason or "").strip()
        if r:
            self.store.append_event(
                ref_id,
                source="agent",
                event="retagged",
                payload={"reason": r},
                conn=conn,
            )

    # ── coercion ────────────────────────────────────────────────────

    @classmethod
    def _coerce_id(cls, id: str | int | list[str | int] | None) -> int:
        if id is None:
            raise BadInput(
                f"{cls._sense()} operations require id=",
                next=f"{render_verb('put', cls.kind, id='<int>')}",
            )
        if isinstance(id, int):
            return id
        if not isinstance(id, str):
            # A list lands here from every verb/view that has no batch
            # form (delete, put, a non-batch verb's internals) and from
            # the kinds that never opted in — a clean refusal naming what
            # does take a list, never an AttributeError.
            raise BadInput(
                f"{cls._sense()} id= takes one integer or handle, "
                f"got {type(id).__name__}",
                next=(
                    "pass one call per ref for this view or operation; "
                    f"plain {render_verb('get', cls.kind, id=[])} accepts a list, "
                    "but not every view or operation does"
                    if cls.batch_ids
                    else "pass one call per ref (id= is not a list)"
                ),
            )
        # Accept the canonical link-target form (`<kind>:<int>`) too —
        # an LLM that copy-pastes a link-target string into id= should
        # not have to strip the kind prefix by hand. Mirrors paper's
        # transparent DOI resolution and youtube's URL-form acceptance.
        s = id.strip()
        prefix = f"{cls.kind}:"
        if s.startswith(prefix):
            s = s[len(prefix) :]
        try:
            return int(s)
        except (ValueError, TypeError):
            # gr514629: a universal handle pasted into the wrong kind's
            # id= (a gripe-reader doing get(kind='gripe', id='pc5155615')
            # on a handle quoted inside the gripe) is not a slug miss —
            # the handle already routes. Say so: get(id='<handle>')
            # resolves it to its own kind (a pc<N> chunk reads that
            # chunk's text, a jo<N> job its card) — a search for the
            # numeric id would send the caller hunting for a row it
            # already named. A chunk handle of a numeric-chunk kind
            # (gc/mb/jc/…) has no direct read — its owning ref's views
            # list the chunks — so name the owning ref instead.
            parsed = handle_registry.parse(s)
            if parsed is not None:
                h_kind, h_chunk, h_pk = parsed
                if h_chunk and h_kind in _no_chunk_handle_read_kinds():
                    hint = (
                        f"{s!r} is a {h_kind} chunk handle — {h_kind} "
                        "chunks have no handle read; they show under "
                        "the owning ref's views "
                        f"({render_verb('get', h_kind, id='<ref>')} lists them)"
                    )
                elif h_chunk:
                    hint = (
                        f"{s!r} is a {h_kind} chunk handle — "
                        f"{render_verb('get', None, id=s)} reads the chunk directly "
                        "(pc<N> paper text, dc<N> draft node, "
                        "pe<N> plan node, …)"
                    )
                elif h_kind == cls.kind:
                    hint = (
                        f"{s!r} is this kind's own handle — the id is "
                        f"{h_pk} (dispatch rewrites the handle for you "
                        f"through the MCP surface)"
                    )
                else:
                    hint = (
                        f"{s!r} is a {h_kind} handle — {render_verb('get', None, id=s)} "
                        "resolves it to its kind, no kind= needed"
                    )
                raise BadInput(
                    f"{cls._sense()} id must be an integer, got {id!r}",
                    next=(
                        hint
                        + f". A {cls.kind} id instead: "
                        + f"{render_verb('search', cls.kind, q='...')}"
                    ),
                ) from None
            # gr48523-adjacent: agents repeatedly pass a slug/filename-style
            # id (e.g. a local memory-file stem like 'backlog_foo') here —
            # this kind has no slug column (dropped slug
            # normalisation; the handle registry computes the handle from the integer
            # id, e.g. `me158`). Spell the recovery path explicitly instead
            # of just naming the constraint, so a caller who guessed wrong
            # doesn't have to discover `search` by trial and error.
            raise BadInput(
                f"{cls._sense()} id must be an integer, got {id!r}",
                next=(
                    f"{cls.kind} has no slug lookup - ids are integers assigned "
                    f"on create. Use {render_verb('search', cls.kind, q='...')} to find "
                    "the numeric id first, then retry with that id."
                ),
            ) from None

    @staticmethod
    def _batch_kinds(*, for_tag: bool) -> set[str]:
        """Kind names of loaded numeric-ref handlers accepting this batch form."""
        found: set[str] = set()
        todo: list[type[NumericRefHandler]] = [NumericRefHandler]
        while todo:
            klass = todo.pop()
            todo.extend(klass.__subclasses__())
            if (klass.batch_ids or (for_tag and klass.tag_batch_ids)) and getattr(
                klass, "kind", None
            ):
                found.add(klass.kind)
        return found

    @classmethod
    def _coerce_ids(
        cls,
        ids: list[Any],
        *,
        cap: int = BATCH_ID_CAP,
        view: str | None = None,
        for_tag: bool = False,
    ) -> list[int]:
        """Normalise ``id=[...]`` to distinct integer ids, order kept.

        Each element takes what the singleton form takes (int, decimal
        string, ``<kind>:<int>``) plus this kind's universal handle
        (``gr123``) — the spelling a search table shows, so ids can be
        copied straight out of one. Refused: a kind without
        batch support for the operation, an empty list, more than ``cap`` IDs, an
        element of another kind.
        """
        if not (cls.batch_ids or (for_tag and cls.tag_batch_ids)):
            takers = sorted(cls._batch_kinds(for_tag=for_tag))
            first = next((i for i in ids if i is not None), "<id>")
            raise BadInput(
                f"{cls.kind} does not take id=[...]",
                next=(
                    f"one call per ref: {render_verb('get', cls.kind, id=first)}; "
                    f"{render_verb('search', cls.kind, q='...')} lists many in one "
                    f"call; kinds that take id=[...]: {', '.join(takers)}"
                ),
            )
        if not ids:
            raise BadInput(
                "id=[] is empty",
                next=(
                    "Retry tag with at least one ref ID and the same tag changes."
                    if for_tag
                    else f"{render_verb('get', cls.kind, id=['<int>'])}"
                ),
            )
        if len(ids) > cap:
            raise BadInput(
                f"id=[...] takes at most {cap} ids, got {len(ids)}",
                next=(
                    f"Split id= into tag calls of at most {cap} IDs each "
                    "with the same tag changes."
                    if for_tag
                    else _id_batch_next(
                        "get",
                        cls.kind,
                        ids,
                        cap=cap,
                        view=view or None,
                    )
                ),
            )
        out: list[int] = []
        for pos, raw in enumerate(ids):
            if isinstance(raw, str):
                parsed = handle_registry.parse(raw)
                if parsed is not None:
                    kind, is_chunk, pk = parsed
                    if kind != cls.kind or is_chunk:
                        raise BadInput(
                            f"id[{pos}]={raw!r} is a {kind} handle, not {cls.kind}",
                            next=f"{render_verb('get', kind, id=raw)}",
                        )
                    ref_id = pk
                else:
                    ref_id = cls._coerce_id(raw)
            elif isinstance(raw, int) and not isinstance(raw, bool):
                ref_id = raw
            else:
                raise BadInput(
                    f"id[{pos}] must be an integer or handle, got {type(raw).__name__}",
                    next=f"{render_verb('get', cls.kind, id=['<int>'])}",
                )
            if ref_id not in out:
                out.append(ref_id)
        return out

    # ── batch forms (``id=[...]``) ─────────────────────────────────

    def _batch_extra_line(self, ref: Ref, tags: list[tuple[str, str]]) -> str | None:
        """Optional kind-specific detail for a batch summary."""
        return None

    def _get_batch(
        self,
        ids: list[Any],
        *,
        view: str | None,
        tag_prefixes: Any = ...,
        max_bytes: int | str | None = None,
    ) -> Response:
        """``get(id=[...])``: one summary block per id, in the order given.

        ``view='list'|'ids'`` takes the compact branch instead: one line
        per id (titles for ``list``), up to :data:`COMPACT_BATCH_ID_CAP`.
        ``view='titles'`` takes the full-title branch: ``refs.title``
        verbatim per id, never cut at the list-view budget — the summary
        and ``view='list'`` truncate titles (gr685126), which hid tail
        rewordings from title-drift checks.

        Summary-shaped by default — each block is the handle, the
        lifecycle tags (closed axes, ``alert-state``), ``prio``, the link
        count and the body's first line. A missing or soft-deleted id is
        a one-line block, not an error for the whole call: the caller
        asked a question about N ids and gets N answers. ``view=`` maps
        the kind's own single-id view over the batch — see
        :meth:`_get_batch_view`; ``max_bytes`` (the caller's stated
        bound, gr676312) pages that view form.
        """
        prefixes = self._parse_tag_prefixes(tag_prefixes)
        compact = view in {"list", "ids"}
        ref_ids = self._coerce_ids(
            ids, cap=COMPACT_BATCH_ID_CAP if compact else BATCH_ID_CAP, view=view
        )
        if view == "titles":
            return self._get_batch_titles(ref_ids)
        if compact:
            refs = self.store.fetch_refs_by_ids(ref_ids, include_deleted=True)
            compact_refs = [
                refs[rid]
                for rid in ref_ids
                if rid in refs
                and refs[rid].kind == self.kind
                and not refs[rid].retired_at
            ]
            rendered = self._id_lines(
                compact_refs, titles=view == "list", row_tag_prefixes=prefixes
            ).splitlines()
            lines = dict(zip((r.id for r in compact_refs), rendered, strict=True))
            for rid in ref_ids:
                if rid not in lines:
                    handle = handle_registry.try_format(self.kind, rid) or str(rid)
                    ref = refs.get(rid)
                    state = (
                        "deleted"
                        if ref and ref.kind == self.kind and ref.retired_at
                        else "not found"
                    )
                    lines[rid] = f"{handle}  {state}"
            return Response(body="\n".join(lines[rid] for rid in ref_ids))
        # ``title``/``index`` name what the summary form already is (one
        # handle + first-line block per id); agents guess them on a batch
        # (gr648736), so read them as the default instead of refusing.
        if view in _BATCH_SUMMARY_VIEWS:
            view = None
        if view is not None:
            return self._get_batch_view(ref_ids, view=view, max_bytes=max_bytes)
        refs = self.store.fetch_refs_by_ids(ref_ids, include_deleted=True)
        live = [r.id for r in refs.values() if r.kind == self.kind and not r.retired_at]
        tag_rows = self.store.ref_tags_bulk(live)
        link_counts = self.store.count_links_for_refs(live)
        sizes = self.store.chunks.body_byte_counts(live)
        chip_map = (
            tag_chips.chips_bulk(
                self.store,
                {rid: self.kind for rid in live},
                keep=prefixes,
                tagged={
                    rid: [(ns, val) for ns, val in pairs if ns == "OPEN"]
                    for rid, pairs in tag_rows.items()
                },
            )
            if tag_prefixes is not ...
            else {}
        )
        blocks: list[str] = []
        titles_truncated = False
        for rid in ref_ids:
            handle = handle_registry.try_format(self.kind, rid) or str(rid)
            ref = refs.get(rid)
            if ref is None or ref.kind != self.kind:
                blocks.append(f"{handle}  not found")
                continue
            if ref.retired_at is not None:
                blocks.append(f"{handle}  deleted")
                continue
            bits = [handle]
            if chips := chip_map.get(rid):
                bits.append(chips)
            for ns, val in tag_rows.get(rid, []):
                if ns != "OPEN":
                    bits.append(f"{ns}:{val}")
                elif val.startswith("alert-state:"):
                    bits.append(val)
            if ref.prio is not None:
                bits.append(f"prio={prio_display(ref.prio)}")
            bits.append(f"links={link_counts.get(rid, 0)}")
            if sz := size_cell(sizes.get(rid, 0)):
                bits.append(sz)
            summary, _rest = _extract_summary(ref.title or "")
            if summary != (ref.title or "").rstrip():
                titles_truncated = True
            blocks.append("  ".join(bits) + "\n" + summary)
            extra = self._batch_extra_line(ref, tag_rows.get(rid, []))
            if extra is not None:
                blocks[-1] += "\n" + extra
        body = f"# {len(ref_ids)} {self._sense()} (batch)\n\n" + "\n\n".join(blocks)
        # The read-one hint names the kind's complete read
        # (:data:`complete_get_view`) — the summary blocks are titles
        # only, and a bare get is not "in full" on a kind whose comments
        # live behind a view (gr572710).
        # Stale batch inputs must not become single-ref drill hints (gr702040).
        if not live:
            return Response(body=body, result_count=len(ref_ids))
        first_live = next(rid for rid in ref_ids if rid in live)
        read_call = render_verb(
            "get", self.kind, id=first_live, view=self.complete_get_view
        )
        nexts = [
            (
                read_call,
                f"read one {self._sense()} in full",
            ),
        ]
        if titles_truncated:
            # gr685126: at least one title was cut at the list-view
            # budget — name the full-title batch read so a title-drift
            # check sees the tail the summary hid. Silent when nothing
            # was cut: no hint pointing at a read the caller doesn't need.
            nexts.append(
                (
                    f"{render_verb('get', self.kind, id=ref_ids, view='titles')}",
                    "full titles for these ids, untruncated",
                )
            )
        nexts.append(
            (
                f"{render_verb('tag', self.kind, id=[], add=[])}",
                "tag these in one transaction",
            )
        )
        body += render_next_section(nexts)
        return Response(body=body, result_count=len(ref_ids))

    def _get_batch_titles(self, ref_ids: list[int]) -> Response:
        """``get(id=[...], view='titles')``: the full title per id, verbatim.

        gr685126: the default batch summary renders titles through
        :func:`_extract_summary` (the :data:`_SUMMARY_MAX_CHARS` list-view
        budget) and ``view='list'`` truncates the same way — a title-drift
        check against draft bullets missed tail rewordings because no
        batch view returned the full title. This view renders
        ``refs.title`` untruncated, one entry per id in the order given;
        a title holding a newline spans lines so the text stays verbatim
        for exact comparison. A missing or soft-deleted id is a one-line
        block, same as the summary form. The id bound stays
        :data:`BATCH_ID_CAP` — full titles are wider than the compact
        list's cells, so the 300-id compact bound does not apply. Whole
        entries are paged under :data:`BATCH_TITLES_PAGE_BYTES`; the
        unread ids ride the ``next:`` call as its id list.
        """
        refs = self.store.fetch_refs_by_ids(ref_ids, include_deleted=True)
        lines: list[str] = []
        for rid in ref_ids:
            handle = handle_registry.try_format(self.kind, rid) or str(rid)
            ref = refs.get(rid)
            if ref is None or ref.kind != self.kind:
                lines.append(f"{handle}  not found")
                continue
            if ref.retired_at is not None:
                lines.append(f"{handle}  deleted")
                continue
            title = (ref.title or "").strip()
            lines.append(f"{handle}  {title}" if title else f"{handle}  (no title)")
        shown = 0
        used = 0
        for line in lines:
            size = len(line.encode("utf-8")) + 1
            if shown and used + size > BATCH_TITLES_PAGE_BYTES:
                break
            shown += 1
            used += size
        rest = ref_ids[shown:]
        body = (
            f"# {len(ref_ids)} {self._sense()} (batch, view='titles')\n\n"
            + "\n".join(lines[:shown])
        )
        if rest:
            body += (
                f"\n\n{len(rest)} more — next: "
                f"{render_verb('get', self.kind, id=rest, view='titles')}"
            )
        return Response(body=body, result_count=shown)

    def _get_batch_view(
        self,
        ref_ids: list[int],
        *,
        view: str,
        max_bytes: int | str | None = None,
        **kw: Any,
    ) -> Response:
        """``get(id=[...], view='…')``: the single-id view mapped per id.

        Runs the kind's own ``get`` once per id, so subclass views keep
        one code path (alert's ``detail``/``full``, gripe's ``comments``,
        the base ``links``/``log``/``raw`` — gr484236's alert-triage
        batch is the driver). ``**kw`` forwards the view's own selectors
        (gripe's ``comment``/``comments``, job's ``file``/``point`` —
        gr552235): the subclass's list route passes them here so
        ``args={'comments': 5}`` windows every block, not none. The id
        count stays bounded by
        :data:`BATCH_ID_CAP` via :meth:`_coerce_ids`; a missing or
        soft-deleted id renders a one-line block, same as the summary
        form. A view-level error (unknown view for the kind) raises on
        the first live id instead of stamping one refusal per id.

        Pages whole blocks under :func:`batch_view_page_cap`
        (gr515524, resized by gr676312 to the explicit-read cap, or to
        the caller's stated ``max_bytes`` when given): a batch whose
        join would overflow emits the ids that fit and names the unread
        rest as the ``next:`` call's id list — a self-describing cursor,
        instead of letting the result budget cut a block mid-text in a
        fitted body.
        """
        stated_cap = coerce_stated_cap(max_bytes) if max_bytes is not None else None
        page_cap = batch_view_page_cap(stated_cap)
        # A stated max_bytes rides the continuation: the cursor must keep
        # the acknowledgement or the next page would cut back to the
        # frame cap.
        block_offset = kw.pop("block_offset", None)
        cont_kw = {**kw, "max_bytes": stated_cap}
        if self.cohort_read and view in ("body", "full"):

            def header(count: int) -> str:
                return f"# gripes 1-{count} of {len(ref_ids)} (batch, view={view!r})"

            def footer(count: int) -> str:
                rest = ref_ids[count:]
                return (
                    f"{len(rest)} more — next: "
                    f"{self._batch_view_call(rest, view, cont_kw)}"
                    if rest
                    else ""
                )

            return self._export_page(
                ref_ids,
                view=view,
                header=header,
                footer=footer,
                selectors=kw,
                block_offset=block_offset,
                page_bytes=page_cap if stated_cap is not None else None,
                stated_cap=stated_cap,
            )

        # One response nonce shared by every record frame in the batch —
        # the MIME-boundary role: same marker spelling, unforgeable
        # close tags (gr739333).
        with record_frame.nonce_scope():
            blocks = [self._read_batch_block(rid, view, kw) for rid in ref_ids]
        shown: list[str] = []
        used = 0
        for block in blocks:
            if shown and used + body_bytes(block) > page_cap:
                break
            shown.append(block)
            used += body_bytes(block) + 2  # the "\n\n" join
        rest = ref_ids[len(shown) :]
        body = (
            f"# {len(ref_ids)} {self._sense()} (batch, view={view!r})\n\n"
            + "\n\n".join(shown)
        )
        if rest:
            body += (
                f"\n\n{len(rest)} more — next: "
                f"{self._batch_view_call(rest, view, cont_kw)}"
            )
        return Response(body=body, result_count=len(shown), stated_max_bytes=stated_cap)

    def _batch_view_call(
        self, ids: list[int], view: str, selectors: dict[str, Any]
    ) -> str:
        args = {k: v for k, v in selectors.items() if v is not None}
        return f"{render_verb('get', self.kind, id=ids, view=view, args=args)}"

    def _batch_block(self, rid: int, *, view: str, **kw: Any) -> str:
        return self.get(id=rid, view=view, **kw).body

    def _read_batch_block(self, rid: int, view: str, selectors: dict[str, Any]) -> str:
        handle = handle_registry.try_format(self.kind, rid) or str(rid)
        try:
            return self._batch_block(rid, view=view, **selectors)
        except NotFound:
            return f"{handle}  not found"
        except Gone:
            return f"{handle}  deleted"

    def _export_page(
        self,
        ids: list[int],
        *,
        view: str,
        header: Callable[[int], str],
        footer: Callable[[int], str],
        selectors: dict[str, Any],
        block_offset: int | None = None,
        page_bytes: int | None = None,
        stated_cap: int | None = None,
    ) -> Response:
        """Pack whole UTF-8 blocks; re-fit with the actual cap and runtime suffix."""
        blocks: list[str] = []
        used = 0
        with record_frame.nonce_scope():
            for rid in ids:
                block = self._read_batch_block(rid, view, selectors)
                size = body_bytes(block)
                if blocks and used + size > (page_bytes or GRIPE_EXPORT_PAGE_BYTES):
                    break
                blocks.append(block)
                used += size + 2
        start = block_offset or 0

        def page(count: int, payload: str, extra: str = "") -> str:
            return "\n\n".join(
                filter(None, (header(count), payload, extra, footer(count)))
            )

        def fit(cap: int) -> str:
            for count in range(len(blocks), 0, -1):
                payload = "\n\n".join(blocks[:count])[start:]
                body = page(count, payload)
                if body_bytes(body) <= cap:
                    return body

            # A single block cannot fit. Resume the same rendering, including
            # the body and selected comments, at a Unicode character boundary.
            payload = blocks[0][start:]

            def cut_note(end: int) -> str:
                call = self._batch_view_call(
                    ids[:1],
                    view,
                    {**selectors, "block_offset": end, "max_bytes": stated_cap},
                )
                return f"… gripe block truncated — rest of gr{ids[0]}: {call}"

            room = cap - body_bytes(page(1, "", cut_note(len(blocks[0])))) - 2
            prefix = payload.encode("utf-8")[: max(0, room)].decode(
                "utf-8", errors="ignore"
            )
            if not prefix:
                raise ResultBudgetExceeded(
                    "gripe export header and continuation leave no room for text",
                    next="increase the result byte budget or narrow the export filters",
                )
            return page(1, prefix, cut_note(start + len(prefix)))

        count = len(blocks)
        body = page(count, "\n\n".join(blocks)[start:])
        return Response(
            body=body,
            result_count=count,
            result_ids=ids[:count],
            budget_fit=fit,
            stated_max_bytes=stated_cap,
        )

    def _cohort_view(
        self,
        tags: list[str],
        *,
        view: str,
        offset: int,
        order_key: str,
        filters: dict[str, Any],
        status: str | None,
        original_tags: list[str] | None,
        selectors: dict[str, Any],
    ) -> Response:
        total = self.store.count_refs(kind=self.kind, tags=tags, **filters)
        refs = self.store.list_refs(
            kind=self.kind,
            tags=tags,
            limit=BATCH_ID_CAP,
            offset=offset,
            order_by=order_key,
            **filters,
        )
        scope = " ".join(tags) or (
            "all statuses" if status == "*" else "filtered gripes"
        )
        if not refs:
            return Response(
                body=f"# gripes 0 of {total} · {scope}\n\ncomplete", result_count=0
            )

        def header(count: int) -> str:
            return f"# gripes {offset + 1}-{offset + count} of {total} · {scope} (cohort, view={view!r})"

        def footer(count: int) -> str:
            end = offset + count
            if end >= total:
                return "complete"
            args = {"offset": end, **selectors}
            return (
                "next: "
                f"{
                    render_verb(
                        'search',
                        self.kind,
                        status=status,
                        tags=original_tags or None,
                        view=view,
                        args=args,
                    )
                }"
            )

        render_args = (
            {"comments": selectors["comments"]} if "comments" in selectors else {}
        )
        return self._export_page(
            [r.id for r in refs],
            view=view,
            header=header,
            footer=footer,
            selectors=render_args,
        )

    def _tag_batch(self, ids: list[Any], **kw: Any) -> Response:
        """``tag(id=[...])``: the same edit on every id, all or nothing.

        Runs the kind's full per-id ``tag`` path (subclass guards, prio
        and meta promotion, ``_after_tag_mutation``) once per id inside
        ``store.atomic()``, so the per-id writes that open their own
        connection join one transaction; the first per-id error aborts
        the call and rolls every id back. The result carries one
        outcome line per id.
        """
        ref_ids = self._coerce_ids(ids, cap=COMPACT_BATCH_ID_CAP, for_tag=True)
        lines: list[str] = []
        with self.store.atomic():
            for rid in ref_ids:
                handle = handle_registry.try_format(self.kind, rid) or str(rid)
                try:
                    resp = self.tag(id=rid, **kw)
                except PrecisError as exc:
                    exc.cause = (
                        f"{handle}: {exc.cause} — batch of {len(ref_ids)} "
                        "rolled back, nothing applied"
                    )
                    exc.args = (exc.cause,)
                    raise
                lines.append(f"{handle}: {resp.body.splitlines()[0]}")
        head = f"tagged {len(ref_ids)} {self._sense()} in one transaction"
        return Response(body=head + "\n" + "\n".join(lines))

    def _edit_batch(self, ids: list[Any], **kw: Any) -> Response:
        """``edit(id=[...])``: the same edit on every id, all or nothing.

        The batch door the other verbs already had (gr514482 — list ids
        used to refuse here while get/tag/link batched, and paper had to
        grow its own one-off batch path). Runs the kind's full per-id
        ``edit`` — every guard, refusal and ``dry_run`` preview included —
        once per id inside ``store.atomic()``, so the per-id writes that
        open their own connection join one transaction and the first
        per-id error rolls every id back. One outcome line per id, like
        :meth:`_tag_batch`.
        """
        ref_ids = self._coerce_ids(ids)
        lines: list[str] = []
        with self.store.atomic():
            for rid in ref_ids:
                handle = handle_registry.try_format(self.kind, rid) or str(rid)
                try:
                    resp = self.edit(id=rid, **kw)
                except PrecisError as exc:
                    exc.cause = (
                        f"{handle}: {exc.cause} — batch of {len(ref_ids)} "
                        "rolled back, nothing applied"
                    )
                    exc.args = (exc.cause,)
                    raise
                lines.append(f"{handle}: {resp.body.splitlines()[0]}")
                lines.extend(f"  {l}" for l in self._edit_batch_detail(resp))
        head = f"edited {len(ref_ids)} {self._sense()} in one transaction"
        return Response(body=head + "\n" + "\n".join(lines))

    def _edit_batch_detail(self, resp: Response) -> list[str]:
        """Extra per-id lines a batch edit keeps under the outcome line.

        Mutation review (gr626866): the per-id first line would drop the
        dependants block a dry-run preview appends and the summary line a
        real edit appends — carry them indented. Kinds whose edits append
        detector advisories override this to keep them too: a batch dry
        run must still show what each id's audit found (review td771291).
        """
        from precis.handlers._dependants_view import dependants_portion

        return dependants_portion(resp.body)

    # ── rendering hooks (subclasses may override) ─────────────────

    def _render_links_view(
        self,
        ref: Ref,
        *,
        of_kind: str | None = None,
        rel: str | None = None,
        direction: str | None = None,
    ) -> Response:
        """Render `view='links'`: outbound + inbound link graph for a ref.

        ``of_kind`` (``args={'of_kind': 'pathway'}``) keeps only links whose
        other endpoint is a ref of that kind (gr472990 case b); ``rel``
        (``args={'rel': 'touched'}``) keeps only links of one relation —
        the same narrowing draft's links view offers (gr514335); and
        ``direction`` (``args={'direction': 'out'}``) renders only one
        side — 'out' keeps this ref's outbound edges, 'in' the inbound
        ones (gr631571). Every neighbour is still resolved, so the
        filter costs no extra query.

        Outbound rows ("→") are stored on this ref as ``src_ref_id``.
        Inbound rows ("←") have this ref as ``dst_ref_id`` — they
        live on someone else's record. We render them as a separate
        section so the agent doesn't confuse the directions.

        Each link line names the other endpoint in canonical
        ``kind:identifier[~pos]`` form so it can be round-tripped
        back into a future ``link(target=…)`` call without any further
        translation.
        """
        out_links = (
            [] if direction == "in" else self.store.links_for(ref.id, direction="out")
        )
        in_links = (
            [] if direction == "out" else self.store.links_for(ref.id, direction="in")
        )

        lines = [f"# {self._sense()} {ref.id} - links"]
        if direction in ("out", "in"):
            lines[0] += f" (direction={direction})"
        if not out_links and not in_links:
            lines.append("")
            lines.append("(no links)")
            lines.append("")
            # MCP critic MINOR-C (round 2, deep pass): the recovery
            # hint used to suggest ``put(link='kind:identifier', rel=…)``.
            # ``put(link=)`` survives on numeric-ref kinds as a
            # create-and-link-in-one shortcut (D3), but the canonical
            # add-link verb for an existing ref is ``link(...)``. Teach
            # that here so the LLM doesn't mix the two idioms when
            # later adding links to refs the caller already has.
            lines.append(
                f"add one with: {render_verb('link', self.kind, id=ref.id, target='kind:identifier', rel='related-to')}"
            )
            return Response(body="\n".join(lines), result_count=0)

        # Pre-fetch every distinct ref touched by either side so we
        # render kind:identifier rather than bare ref_ids. One round
        # trip per unique target keeps this O(N) on link count
        # rather than O(N) on (link × DB-query).
        endpoint_ids: set[int] = set()
        for link in out_links:
            endpoint_ids.add(link.dst_ref_id)
        for link in in_links:
            endpoint_ids.add(link.src_ref_id)
        endpoints = self._fetch_endpoints(endpoint_ids)
        # Another owner's (or a deleted) profile is no row at all (gr490266).
        from precis import profiles

        hidden = profiles.hidden_ids(self.store, endpoints.values())
        if hidden:
            out_links = [lk for lk in out_links if lk.dst_ref_id not in hidden]
            in_links = [lk for lk in in_links if lk.src_ref_id not in hidden]
            if not out_links and not in_links:
                lines += ["", "(no links)", ""]
                lines.append(
                    f"add one with: {render_verb('link', self.kind, id=ref.id, target='kind:identifier', rel='related-to')}"
                )
                return Response(body="\n".join(lines), result_count=0)

        if rel is not None:
            out_links = [lk for lk in out_links if lk.relation == rel]
            in_links = [lk for lk in in_links if lk.relation == rel]
            lines[0] += f" (rel={rel})"
            if not out_links and not in_links:
                lines += ["", f"(no links matching rel={rel!r})"]
                return Response(body="\n".join(lines), result_count=0)
        if of_kind is not None:
            out_links = [
                lk
                for lk in out_links
                if getattr(endpoints.get(lk.dst_ref_id), "kind", None) == of_kind
            ]
            in_links = [
                lk
                for lk in in_links
                if getattr(endpoints.get(lk.src_ref_id), "kind", None) == of_kind
            ]
            lines[0] += f" (kind={of_kind})"
            if not out_links and not in_links:
                lines += ["", f"(no links to kind {of_kind!r})"]
                return Response(body="\n".join(lines), result_count=0)

        statuses = record_frame.status_cells(
            self.store,
            {lk.dst_ref_id for lk in out_links} | {lk.src_ref_id for lk in in_links},
        )
        if out_links:
            lines.append("")
            lines.append("## outbound")
            for link in out_links:
                lines.append(self._format_link_line(link, endpoints, "→", statuses))
        if in_links:
            lines.append("")
            lines.append("## inbound")
            for link in in_links:
                lines.append(self._format_link_line(link, endpoints, "←", statuses))
        return Response(
            body="\n".join(lines), result_count=len(out_links) + len(in_links)
        )

    def _fetch_endpoints(self, ref_ids: set[int]) -> dict[int, Ref]:
        """Bulk-fetch refs by id, returning ``{id: Ref}``.

        Thin delegate to :meth:`Store.fetch_refs_by_ids`. Kept as a
        method here (instead of inlining at the call site) because
        subclasses / tests may want to override it with a canned
        endpoint dict. Soft-deleted refs are retained so a link
        to a tombstoned ref still renders with a deletion marker.
        """
        return self.store.fetch_refs_by_ids(ref_ids)

    @staticmethod
    def _format_link_line(
        link: Link,
        endpoints: dict[int, Ref],
        arrow: str,
        statuses: dict[int, str] | None = None,
    ) -> str:
        """Format one link row as ``arrow kind:id[~pos]  (relation) · linked YYYY-MM-DD``.

        The arrow encodes direction:
          - ``→``  this ref's outbound link
          - ``←``  inbound — someone else's ref points here

        For inbound, we display the source ref's identifier so the
        agent can navigate "upstream" easily. The trailing ``linked``
        stamp is the edge's own ``links.created_at`` day — the row's
        age without a logbook round-trip (gr592952).
        """
        if arrow == "→":
            other_id, other_pos = link.dst_ref_id, link.dst_ord
        else:
            other_id, other_pos = link.src_ref_id, link.src_ord

        ref = endpoints.get(other_id)
        # gr592952: the edge's own age rides every row — view='links' used
        # to carry no timestamp at all, so "what arrived this week" could
        # not be read off a links page (the gr592952 gripe's first door).
        linked = (
            (
                link.created_at.replace(tzinfo=UTC)
                if link.created_at.tzinfo is None
                else link.created_at.astimezone(UTC)
            )
            .date()
            .isoformat()
        )
        # gr555998 round 3: an endpoint this surface may not read — an
        # out-of-scope conv or a ref of a gated kind — collapses to the
        # same opaque placeholder the eye rings print; the relation the
        # surfaced ref recorded stays visible.
        from precis.utils.surface_scope import masked_ref_placeholder

        placeholder = masked_ref_placeholder(ref)
        if placeholder is not None:
            return f"{arrow} {placeholder}  ({link.relation}) · linked {linked}"
        if ref is None:
            target = f"<unknown ref {other_id}>"
        else:
            ident = ref.slug if ref.slug is not None else str(ref.id)
            # ref-level link → the record's universal handle.
            # A block-level link keeps the legacy ``kind:slug~pos`` (still
            # valid input); the chunk handle needs the chunk_id, which this
            # static render doesn't have.
            if other_pos is None:
                target = handle_registry.try_format(ref.kind, ref.id) or (
                    f"{ref.kind}:{ident}"
                )
            else:
                target = f"{ref.kind}:{ident}~{other_pos}"
            if ref.retired_at is not None:
                target += " (deleted)"
        # gr626896: the edge's own why renders after the relation —
        # ``meta.reason='.'`` (reviewed-obvious) prints as a bare period;
        # a ``considered`` edge prints its verdict line (gr662069).
        # gr739333: a lifecycle endpoint carries its status token on the
        # row — a done todo in a link table must not read as live work.
        status = (statuses or {}).get(other_id)
        token = f" [{status}]" if status else ""
        return (
            f"{arrow} {target}{token}  ({link.relation}){link_why_suffix(link.meta)}"
            f" · linked {linked}"
        )

    # F8 rel-name → inbound-passive-form mapping (``_INVERSE_REL``) moved
    # to ``precis.handlers._links_render`` alongside the rest of
    # :meth:`_render_links_section`'s formatting helpers — this method's
    # own ``←``/``→`` view (:meth:`_render_links_view`) uses the raw
    # ``(relation)`` suffix instead and never needed the passive form.

    def _render_raw(
        self, ref: Ref, tags: list[Tag], *, meta_key: str | None = None
    ) -> str:
        return render_raw(self.store, ref, tags, meta_key=meta_key)

    def _render_meta_view(self, ref: Ref) -> str:
        """``view='meta'`` — the ref's full ``meta`` dict as JSON
        (gr613470). The card surfaces title/body/tags but never the
        ``meta`` a kind's behaviour lives in (todo's ``workspace``/
        ``llm_tier``, a job's run params, a finding's ``reground_log``);
        the refused-call ledger kept re-issuing this spelling. The
        same render todo introduced under gr573038, generalised onto
        every numeric-ref kind. ``view='raw'`` stays the wider read
        (meta + scalars + tags + links); the kind-level key inventory
        is ``search(kind=<K>, view='meta')``."""
        import json

        return f"# {self._sense()} {ref.id} — meta\n" + json.dumps(
            ref.meta or {}, indent=2, sort_keys=True, default=str
        )

    def _render_tags_view(self, ref: Ref) -> str:
        """``view='tags'`` — the ref's tag set, one per line
        (gr613470). The kind-level axis/value counts stay on
        ``search(kind=<K>, view='tags')``."""
        tags = self.store.tags_for(ref.id)
        lines = [f"# {self._sense()} {ref.id} — tags"]
        lines += [str(t) for t in tags] or ["(no tags)"]
        return "\n".join(lines)

    def _render_links_section(
        self, ref: Ref, *, limit: int | None = None, priority: bool = False
    ) -> str:
        """F8: render the Links: TOON sub-section for a single-ref get.

        Thin delegate to the shared free function (extracted so
        ``Handler``-direct kinds — paper, draft, structure, cad, pcb,
        plan, pres, patent — that aren't ``NumericRefHandler``
        subclasses can render the same section from their own
        ``view='links'`` without duplicating the logic — the paper
        link-blindness fix).

        ``limit``/``priority`` default to the original unbounded/id-order
        behaviour; ``view='raw'`` and the bare-``get`` append both pass
        ``limit=DEFAULT_LINK_ROW_CAP, priority=True`` (gr311344, gr489582).
        """
        from precis.handlers._links_render import render_links_section

        return render_links_section(self.store, ref, limit=limit, priority=priority)

    def _render_one(self, ref: Ref, tags: list[Tag]) -> str:
        """Default single-ref view: id header + body + tag line.

        Subclasses with a richer body shape override.
        """
        out = [
            f"# {self._sense()} {ref.id}",
            "",
            record_frame.neutralize(ref.title),
        ]
        if tags:
            out.append("")
            out.append("tags: " + " ".join(str(t) for t in tags))
        return "\n".join(out)

    def _list_row_time_cells(self, ref: Ref, now: datetime) -> dict[str, str]:
        """Timestamp cells for one listing row.

        Default: whole-day ``age`` since ``updated_at`` — answers "is
        this stale?" for long-lived kinds (memory, todo, gripe), where
        an edit bumps the age back to 0 and day granularity is enough.
        Kinds whose staleness question needs finer granularity (alerts —
        gr648197: same-day rows all read as age 0, so a live alert was
        indistinguishable from a stale one) override this with scaled
        ages and/or absolute stamps. The dict's keys become the table
        columns where ``age`` sits.
        """
        return {"age": str(max(0, (now - ref.updated_at).days))}

    def _render_hits_table(
        self, refs: list[Ref], *, row_tag_prefixes: tuple[str, ...] | None = None
    ) -> str:
        """Render a list of refs as a single TOON table.

        Columns: ``id | word? | status? | tags? | summary | remaining_words? |
        links? | age? | size?``. ``word`` rides only while the session's
        word-handle switch is on. A column in ``list_drop_constant_cols``
        is omitted when every row on the page has an empty or zero value.
        Columns:
          - ``id``: the universal handle (``gr5``, ``me158``) — the one
            address form; no separate ``kind`` column, it is constant
            per single-kind listing (gr572710).
          - ``word``: the ref's two-word spoken handle — present only
            while the session's word-handle switch is on (gr674040;
            opt-in per the 12 Nov ruling).
          - ``status``: lifecycle kinds only — the ``STATUS:``/state value.
          - ``tags``: rank-ordered chips, when any row has one. A kind
            with :data:`list_row_tag_prefixes` (gripe → ``cluster:``)
            shows only the keep-list chips here.
          - ``summary``: the body's first line in full (no truncation —
            scannable in one glance is the whole point).
          - ``remaining_words``: words *after* the first line, so the
            agent knows how much body is hiding behind the id.
          - ``links``: total edges touching this ref (in + out),
            batched into one COUNT across the page.
          - ``age``: integer days since ``updated_at`` (default; a kind
            overrides via ``_list_row_time_cells`` — alerts carry a
            scaled age plus first-raised/last-reported stamps,
            gr648197). Answers "is this stale?" at a glance; an edit
            bumps it back to 0 (tag writes don't touch ``updated_at``).

        Body source is ``ref.title`` for numeric-ref kinds (memory,
        todo, gripe-body). Side chunks (gripe comments) aren't
        included — they show up on the get= fetch.
        2026-06-13 redesign per "scan in one glance" SOUL guidance.
        """
        from precis.format import render_agent_table

        if not refs:
            return ""
        link_counts = self.store.count_links_for_refs([r.id for r in refs])
        sizes = self.store.chunks.body_byte_counts([r.id for r in refs])
        lifecycle = self.kind in _BROWSE_TERMINALS
        tag_rows = self.store.ref_tags_bulk([r.id for r in refs])
        chip_rows = tag_rows
        if lifecycle:
            # The status column already carries the lifecycle tag;
            # repeating it as a chip says nothing new.
            chip_rows = {
                rid: [
                    (ns, v)
                    for ns, v in pairs
                    if ns != "STATUS"
                    and not (self.kind == "alert" and v.startswith("alert-state:"))
                ]
                for rid, pairs in tag_rows.items()
            }
        chip_map = tag_chips.chips_bulk(
            self.store,
            {int(r.id): self.kind for r in refs},
            keep=row_tag_prefixes
            if row_tag_prefixes is not None
            else self.list_row_tag_prefixes,
            tagged=chip_rows,
        )
        any_chips = bool(chip_map)
        marks = self._list_row_marks(refs)
        now = datetime.now(UTC)
        time_cells = [self._list_row_time_cells(r, now) for r in refs]
        words_on = word_handle_session.enabled()
        rows: list[dict[str, str]] = []
        for r, cells in zip(refs, time_cells):
            body = r.title or ""
            summary, remaining_words = _extract_summary(body)
            state = "unspecified"
            if lifecycle:
                for ns, val in tag_rows.get(r.id, []):
                    if ns == "STATUS":
                        state = val
                    elif self.kind == "alert" and val.startswith("alert-state:"):
                        state = val.partition(":")[2]
            rows.append(
                {
                    # the universal handle (e.g. ``me158``) is the
                    # one address form, replacing the bare numeric id.
                    "id": handle_registry.try_format(self.kind, r.id) or str(r.id),
                    # the two-word spoken handle, opt-in per session (gr674040)
                    **({"word": to_words2(int(r.id))} if words_on else {}),
                    **({"status": state} if lifecycle else {}),
                    **({"tags": chip_map.get(int(r.id), "")} if any_chips else {}),
                    "summary": summary,
                    "remaining_words": str(remaining_words),
                    "links": str(link_counts.get(r.id, 0)),
                    **cells,
                    "size": size_cell(sizes.get(int(r.id), 0)),
                    **({"stale": marks.get(r.id, "")} if marks else {}),
                }
            )
        schema = [
            "id",
            *(["word"] if words_on else []),
            "summary",
            "remaining_words",
            "links",
            *time_cells[0],
            "size",
        ]
        word_shift = 1 if words_on else 0
        if lifecycle:
            schema.insert(1 + word_shift, "status")
        if any_chips:
            schema.insert((2 if lifecycle else 1) + word_shift, "tags")
        if marks:
            schema.append("stale")
        schema = [
            col
            for col in schema
            if col not in self.list_drop_constant_cols
            or any(row[col] not in ("", "0") for row in rows)
        ]
        rows = [{col: row[col] for col in schema} for row in rows]
        return render_agent_table(rows, schema=schema)

    def _render_create_ack(self, ref_id: int) -> Response:
        """Acknowledgement returned by `put` on create.

        Default shape: ``created <kind> id=N.`` + TOON Next: trailer
        listing one or two useful follow-ups. Uses ``self.kind`` (the
        kwarg spelling, e.g. ``anki``) — *not* ``self._sense()`` (the
        prose noun, e.g. ``anki card``) — so the header matches the
        kwarg agents pass on put/tag/link/get. Broad-pass finding #9.

        Subclasses override to add kind-specific hints (e.g. todo's
        STATUS:doing transition, gripe's append-comment recipe).
        """
        # surface the universal handle on create so the agent
        # learns the one address form it'll see in output (e.g. ``me158``).
        handle = handle_registry.try_format(self.kind, ref_id)
        ident = handle or f"id={ref_id}"
        body = f"created {self.kind} {ident}."
        body += render_next_section(self._create_ack_next_hints(ref_id))
        return Response(body=body, ref_id=ref_id)

    def _create_ack_next_hints(self, ref_id: int) -> list[tuple[str, str]]:
        """Default TOON Next: rows for the create-ack trailer.

        Generic recipes that work on every numeric-ref kind. Subclasses
        prepend their own (status transitions, comment appends, etc.).
        """
        return [
            (
                f"{render_verb('get', self.kind, id=ref_id)}",
                f"read this {self._sense()}",
            ),
            (
                f"{render_verb('tag', self.kind, id=ref_id, add=[])}",
                "add tags",
            ),
            (
                f"{render_verb('delete', self.kind, id=ref_id)}",
                f"delete this {self._sense()}",
            ),
        ]

    def _check_list_id_view(self, id: str, view: str | None) -> None:
        """gr572708: refuse ``view=`` on a ``/<x>`` list id.

        A ``/<x>`` id is already the listing — ``view=`` is never
        consulted on this path, so an unknown view (id='/rules',
        view='attention') used to render the whole list anyway: a
        silent success with a fat payload. Refuse it the way a
        concrete id refuses an unknown view, naming the list selectors
        the kind does take. 'index'/'ids'/'list' fold to the default
        listing first — they mean "just the listing" anyway
        (gr492994). Subclasses that intercept a ``/<x>`` id ahead of
        the base dispatch (agentlog's '/traces', taxon's '/coverage',
        alias's '/'/'/stale') call this before their early return so
        the refusal is the same shape everywhere.
        """
        if plain_listing_view(view, ()) is None:
            return
        views = self._supported_list_views()
        raise Unsupported(
            f"list id {id!r} takes no view= (got {view!r}); view= "
            f"applies to a concrete {self._sense()} id",
            options=list(views),
            next=(
                f"drop view= and re-issue: {render_verb('get', self.kind, id=id)}"
                f"; the list selectors live in id=: "
                + ", ".join(f"'/{v}'" for v in views)
            ),
        )

    def _supported_list_views(self) -> tuple[str, ...]:
        """Names of the list views this kind accepts via ``id='/<view>'``.

        Used by the unsupported-view error path to surface a working
        list of recovery options (the MCP critic flagged a dangling
        ``see precis-<kind>-help`` hint pointing at a skill file that
        doesn't exist; enumerating views inline avoids that whole
        class of bug).

        Subclasses extending ``_list_view`` should override this and
        include any kind-specific names they handle (todo: ``open``,
        ``done``, …). The base class only ships
        ``recent``.
        """
        return ("recent",)

    def _search_view_names(self) -> frozenset[str]:
        """View names that live on ``search``, not ``get``.

        When a caller passes one of these to ``get()`` with no ``id=``,
        the base redirects to ``search`` with a targeted hint instead of
        the generic "requires id=" (gr48523). Default: none; subclasses
        with search-side views (todo's ``projects``/``doable``/…) override.
        """
        return frozenset()

    def _check_list_selectors(
        self,
        view: str,
        page: Any,
        page_size: Any = None,
        sort: Any = None,
        closed_since: Any = None,
        closed_until: Any = None,
    ) -> tuple[int, int | None]:
        """Parse + gate the paging selectors on an ``id='/<view>'`` read.

        Returns ``(page, page_size)`` for the caller to dispatch on.
        ``page``/``page_size`` must be positive integers. On a view not in
        :attr:`paged_list_views` any selector — ``page>1``, ``page_size``,
        ``sort``, ``closed_since``/``closed_until`` — refuses with a pointer
        at ``search`` instead of silently returning page 1 (gr497175).
        Subclasses that intercept a ``/<x>`` id ahead of the base dispatch
        to pass their own ``args=`` through (llm's ``/health``) call this
        before rendering so the refusal is the same shape everywhere.
        """
        try:
            n = 1 if page is None else int(page)
        except (TypeError, ValueError):
            n = 0
        if n < 1:
            raise BadInput(
                f"page must be a positive integer, got {page!r}",
                next=f"{render_verb('get', self.kind, id=f'/{view}', page=1)}",
            )
        ps: int | None = None
        if page_size is not None:
            try:
                ps = int(page_size)
            except (TypeError, ValueError):
                ps = 0
            if ps < 1:
                raise BadInput(
                    f"page_size must be a positive integer, got {page_size!r}",
                    next=f"{render_verb('get', self.kind, id=f'/{view}', page_size=20)}",
                )
        if view in self.paged_list_views:
            return n, ps
        if (
            n > 1
            or ps is not None
            or sort is not None
            or closed_since is not None
            or closed_until is not None
        ):
            bad = (
                f"page={n}"
                if n > 1
                else f"page_size={ps}"
                if ps is not None
                else f"sort={sort!r}"
                if sort is not None
                else "closed_since=/closed_until="
            )
            # The verb refuses ``page=`` on every numeric-ref kind
            # (gr530420, gr634204): naming it in ``next`` would
            # advertise a call that errors. ``tags=`` is the
            # enumeration door the shared ``search`` accepts on all
            # these kinds (``_list_by_tags``); ``page_size`` bounds it.
            raise BadInput(
                f"id='/{view}' on kind={self.kind!r} has no pages ({bad})",
                next=[
                    f"{render_verb('search', self.kind, q='<query>', page_size=100)}",
                    f"{render_verb('search', self.kind, tags=['<tag>'], page_size=100)}",
                ],
            )
        return n, ps

    def _list_view_paged(
        self,
        view: str,
        page: Any,
        page_size: Any = None,
        sort: Any = None,
        closed_since: Any = None,
        closed_until: Any = None,
    ) -> Response | None:
        """Route ``get(id='/<view>', page=N)`` to ``_list_view``.

        Views in :attr:`paged_list_views` receive ``page=`` (and the
        canonical ``page_size=``, gr514469) plus a ``sort=`` (td596982:
        gripe's ``/open`` accepts the shared queue vocabulary — a paged
        override must declare the kwarg); any other view refuses
        ``page>1``, a ``page_size`` or a ``sort`` with a pointer at
        ``search`` instead of silently returning page 1 (gr497175).
        """
        n, ps = self._check_list_selectors(
            view, page, page_size, sort, closed_since, closed_until
        )
        if view in self.paged_list_views:
            # Only views in ``paged_list_views`` take ``page=``/``sort=``;
            # the base signature stays ``(view)`` so non-paging overrides
            # still match.
            paged: Any = self._list_view
            resp: Response | None = paged(
                view,
                page=n,
                page_size=ps,
                sort=sort,
                closed_since=closed_since,
                closed_until=closed_until,
            )
            return resp
        return self._list_view(view)

    def _list_view(self, view: str) -> Response | None:
        """Handle ``id='/recent'`` and friends.

        Default returns the most recent 20 refs in reverse-chronological
        order. Subclasses with richer list semantics (todo's open /
        blocked / done filters) override.

        Returning ``None`` means "I don't recognize this view" — the
        base then raises ``Unsupported``.
        """
        if view in ("", "recent"):
            refs = self.store.list_refs(kind=self.kind, limit=20)
            if not refs:
                # Even empty lists carry a Next: trailer so the agent
                # has a hint how to populate the kind. The MCP critic
                # flagged the silent empty-trailer response as a
                # consistency violation across kinds.
                body = f"no {self._sense()} entries yet"
                body += render_next_section(
                    [
                        (
                            f"{render_verb('put', self.kind, text='...')}",
                            f"create your first {self._sense()}",
                        ),
                    ]
                )
                return Response(body=body, result_count=0)
            # F14: render as TOON, with an adaptive ``tags`` column.
            # When at least one ref carries tags, surface them so the
            # agent sees the classification on recall; when no ref has
            # tags, drop the column entirely to avoid noise on the
            # common "all-default" case.
            tags_per_ref = {r.id: self.store.tags_for(r.id) for r in refs}
            any_tagged = any(tags_per_ref[r.id] for r in refs)
            words_on = word_handle_session.enabled()
            rows: list[dict[str, str]] = []
            for r in refs:
                preview = (r.title[:80] + "…") if len(r.title) > 80 else r.title
                row: dict[str, str] = {
                    "id": handle_registry.try_format(self.kind, r.id) or str(r.id),
                    "preview": preview,
                }
                if words_on:
                    row["word"] = to_words2(int(r.id))
                if any_tagged:
                    row["tags"] = " ".join(str(t) for t in tags_per_ref[r.id])
                rows.append(row)
            from precis.format import render_agent_table

            schema = ["id", "preview", "tags"] if any_tagged else ["id", "preview"]
            if words_on:
                schema.insert(1, "word")
            head = f"# recent {self._sense()} ({len(refs)})"
            body = f"{head}\n\n" + render_agent_table(rows, schema=schema)
            body += render_next_section(
                [
                    (
                        f"{render_verb('get', self.kind, id=refs[0].id)}",
                        f"read full {self._sense()} text + tags",
                    ),
                    (
                        f"{render_verb('put', self.kind, text='...')}",
                        f"capture a new {self._sense()}",
                    ),
                ]
            )
            return Response(body=body, result_count=len(refs))
        return None
