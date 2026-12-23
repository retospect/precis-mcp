"""Batch limits, time windows and rendering helpers used by the active handlers."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from precis._result_budget import explicit_read_cap
from precis.errors import BadInput
from precis.mcpd.verbcall import render_verb
from precis.store import Tag
from precis.utils.time_span import SPAN_FORMS, span_ago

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


_COUNT_GROUP_BY_META = re.compile(r"^meta\.([A-Za-z_][A-Za-z0-9_]*)$")
_COUNT_GROUP_BY_TAG = re.compile(r"^tag:([A-Za-z][A-Za-z0-9_-]*)$")
#: An open-axis ``LIKE 'prefix:%'`` stays safe under ``_like_escape``;
#: the charset admits ``_``, which LIKE would otherwise read as "any char".
_COUNT_MAX_FACETS = 3
#: Facet rows rendered per group_by — past this the answer is a dump, not
#: a count. The store caps the GROUP BY at the same bound.
_COUNT_GROUP_LIMIT = 200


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


_BROWSE_TERMINALS: dict[str, tuple[str, ...]] = {
    "todo": ("STATUS:done", "STATUS:won't-do", "STATUS:abandoned"),
    "gripe": ("STATUS:done", "STATUS:wontfix"),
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
