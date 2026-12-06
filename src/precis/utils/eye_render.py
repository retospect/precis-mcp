"""Per-kind eye render — an eye's *neighborhood* depends on its
kind, so the ladder generalizes but its shape does not:

- **Tree kinds** (``draft`` / ``plan``): reading-order neighborhood — the
  :func:`precis.utils.fisheye.render_fisheye` span + reference ring.
- **Doc kinds** (``paper`` / ``patent`` / ``web`` / ``datasheet`` / ``cfp``): a
  long ingested document with no heading tree, so its structure *is* the
  per-chunk KeyBERT clustering. The eye renders that dynamic
  **keyword-cluster TOC** around the eyeball — similar chunks grouped for
  separate exploration:

  * A **whole-doc eye** (``pa5``) is the cluster *map*: one row per cluster,
    keyed by its lead **chunk handle** ``pc<id>`` + keyword label — a skimmable
    shape you drill by placing an eye on a ``pc`` handle. A whole-doc eye
    never spills verbatim text; reading real text is always a deliberate
    drill to a chunk eye.
  * A **chunk eye** (``pc13234``) is a fisheye *within* its cluster: the chunks
    before it and after it as summary lines (each its own ``pc`` handle to drill),
    the eye chunk itself verbatim (or a summary at ``summary``), and every *other*
    cluster collapsed to a one-line label. So focusing a chunk opens its
    neighborhood and leaves the rest of the paper as a drillable map.

  Everything is addressed by its universal ``pc<id>`` handle — the
  legacy ``slug~pos`` form is never emitted here.
- **Link kinds** (``memory`` / ``finding`` / …): the ref renders as its note
  (title → gist → body), and at ``fisheye+1hop`` it grows its **link
  neighborhood** — every ref linked to it, **either direction**, with the
  relation as it reads from this side (``serves`` out, ``served-by`` in),
  under one heading per ring group (``refeye.RING_GROUPS``: claim graph,
  roadmap, taxonomy, concepts, parts, argument, notes) and capped per
  label. A note linked to a paper surfaces when you fisheye the paper (via
  the doc eye's ring) and the paper surfaces when you fisheye the note.
  A structure's incoming quest-log citations stay as individual entries,
  grouped by stored section or entry type, so the candidate exposes its
  reasoning instead of collapsing it into a single quest row.

- **Skill eyes** (``sk:<slug>``): a skill is file-backed, not refs-backed, so
  it has no numeric pk for ``handle_registry.parse``'s decimal grammar
  (keeps ``skill`` on its existing slug addressing rather than
  folding it into the registry — see that module's docstring). A skill eye
  is dispatched on its ``sk:`` prefix ahead of the decimal parse and renders
  straight from the skill corpus (``handlers.skill``'s own accessors —
  ``_load_skill`` / ``_skill_title``, the same ones ``SkillHandler.get``
  uses). Since gr568475 a skill *is* treated as the H2 tree it literally
  is: ``sk:<slug>~N`` focuses one section and renders through the shared
  tree-kind spatial ladder (:func:`precis.utils.fisheye.render_fisheye_span`
  over a ``chunk_by_h2`` adapter — verbatim center, graduated summary/kwd
  neighbours), and a whole-skill ``sk:<slug>`` at ``fisheye`` renders the
  **section map** (one ``~N`` row per section, never the body — the old
  two-rung bookmark-or-body special case is gone). ``verbatim`` still
  renders the body; ``summary`` the front-matter ``summary:``/synopsis.
  The *link* ring is the ``[[slug]]`` wikilinks, derived from the shared
  :class:`~precis.skill_index.SkillGraph` rather than stored edges
  (gr572706 ruling — outbound ``see-also``, inbound ``see-also-by``):
  ``fisheye+1hop`` appends it, ``fisheye+2hop`` the second hop as counts,
  and ``q='<label>'`` / ``q='skill:<label>'`` expand one group, both in the
  link-kind shape.

Reached from every kind's ``get`` through one door: ``get(kind=K, id=…,
extent=<rung>)`` (or a ladder label in ``view=``) is routed by the
dispatcher to :meth:`precis.protocol.Handler.eye`, whose default resolves
``(kind, id)`` to a handle via :mod:`precis.handlers._eye` and calls
:func:`render_eye`; a kind with no graph node (a codeless provider, a
file-backed kind, ``tag``, a whole draft/plan) answers ``Unsupported``
there with the reason in one sentence. The browser form is
``/eye/<handle>`` (``precis_web.routes.eye``). The composer
(:func:`precis.utils.working_set_render.render_working_set`) also
dispatches non-tree eyes here, for multi-eye working-set assembly
(planner/dream passes) — that composer's own eye-placement loop is
worker-internal, not an agent-facing verb.
"""

from __future__ import annotations

import logging
import weakref
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import psycopg

from precis._result_budget import size_cell
from precis.errors import BadInput, NotFound
from precis.mcpd.verbcall import render_verb
from precis.store.types import _CLOSED_VOCAB, Tag
from precis.utils import handle_registry
from precis.utils.entity_courtesy import (
    courtesy_lines,
    entity_handles,
    safe_entity_states,
)
from precis.utils.inject_scan import cache_body_notice
from precis.utils.link_tag_ops import (
    CONSIDERED_VERDICT_LABELS,
    LinkWhy,
    link_reason_suffix,
    link_why,
)
from precis.utils.refeye import RING_GROUP_KIND_RANK, RING_GROUPS, ring_group
from precis.workers.working_set import Extent

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from precis.store.store import Store

#: Fetch caches with record eyes. The verdict is stored on cache_state.
_CACHE_EYE_KINDS = frozenset(
    {
        "chem",
        "perplexity-reasoning",
        "perplexity-research",
        "semanticscholar",
        "web",
        "websearch",
        "wikipedia",
        "youtube",
    }
)

#: Reading-order tree kinds — routed to the spatial fisheye.
_TREE_KINDS: frozenset[str] = frozenset({"draft", "plan"})

#: Long ingested documents whose structure is per-chunk KeyBERT clustering
#: rather than a heading tree — routed to the keyword-cluster fisheye.
#:
#: NOT a pure ``KindSpec.corpus_role`` derivation (kept hand-maintained on
#: purpose, pinned by ``tests/test_kind_totality.py``): ``web`` carries no
#: ``corpus_role`` (it's a fetched-cache provider, not a document-family
#: kind) yet legitimately belongs here — a scraped page has body chunks and
#: no heading tree, same as a paper. A pure ``corpus_role in ("evidence",
#: "spec")`` derivation would therefore *drop* ``web`` from this set, which
#: is exactly the dangerous direction ("derived set removes a hand-
#: maintained member") that stays a hand call rather than an auto-swap.
#: ``edgar`` is here by the matching human call: a long SEC filing with
#: section-labelled body chunks is the same shape as a patent, so an
#: ``eg<id>`` eye gets the cluster-TOC renderer, not the link-kind note one.
#: ``youtube`` joined for gr702962 the same way: a fetched transcript is a
#: chunked document with no heading tree. (websearch / perplexity-* stay
#: link-kind eyes — a search answer is a note-shaped response, not a doc.)
_DOC_KINDS: frozenset[str] = frozenset(
    {"paper", "patent", "web", "datasheet", "cfp", "edgar", "youtube"}
)

_SUMMARY_CAP = 300
log = logging.getLogger(__name__)

_VERBATIM_CAP = 4000
_NEIGHBOR_TITLE_CAP = 80
#: Per-relation cap on the ``fisheye+1hop`` link neighborhood — a claim hub
#: can carry dozens of evidence edges, so a flat uncapped dump per relation
#: group is replaced by this cap plus a visible overflow line (no silent
#: truncation).
_NEIGHBOR_GROUP_CAP = 8
#: Passage handles a collapsed row prints before its ``· +N more`` tail —
#: a hub paper can ground a claim at dozens of chunks; the row lists the
#: first few and counts the rest.
_RING_PASSAGE_CAP = 4
_CHUNK_SUMMARY_CAP = 140
#: Keep the cluster map / label lists skimmable even on a huge doc; the
#: clusterer already caps the top level, this bounds the collapsed labels.
_MAP_CLUSTER_CAP = 20


def _scope_masks(ref: Any) -> bool:
    """True when ``ref`` renders as an opaque neighbour on this surface —
    a conv outside the bound read scope or a ref of a gated kind
    (``precis.utils.surface_scope``). The ring prints the placeholder,
    never the title, keywords or excerpt; applied at every hop
    (gr555998 follow-up, ``PRECIS_CONV_READ_SCOPE`` /
    ``PRECIS_KINDS_DISABLED``)."""
    from precis.utils.surface_scope import masked_ref_placeholder

    return masked_ref_placeholder(ref) is not None


#: Forward-biased summary window *within* the eye's home cluster (mirrors the
#: draft fisheye's falloff): a keyword-homogeneous section can cluster into
#: dozens of chunks, so show the eye's neighbours and collapse the far tail
#: to a ``⋯ N more ⋯`` marker rather than dumping the whole section.
_HOME_BACK = 6
_HOME_FWD = 12

#: Prefix marking a skill eye's handle. ``handle_registry.parse`` only
#: decodes ``<2-char code><digits>`` and ``skill`` has no numeric pk (file-
#: backed, slug-addressed — see that module's docstring), so a skill eye
#: uses its own ``sk:<slug>`` shape and is dispatched here, ahead of the
#: decimal parse, rather than folded into the registry's grammar.
_SKILL_HANDLE_PREFIX = handle_registry.code_for_kind("skill") + ":"

#: The closed ``SPACE:`` tag axis (`me693606`
#: §Pillar-review deltas) — the partition a ``space=`` ring filter selects
#: inside. Derived from the store's closed vocabulary so a new SPACE value
#: (e.g. ``design-conventions``) is filterable everywhere at once; kept as
#: this module's name so the renderer and the web pages
#: (``precis_web.graph_filters``) share one list.
SPACE_AXIS: frozenset[str] = _CLOSED_VOCAB["SPACE"]


@dataclass(frozen=True)
class RingFilter:
    """A narrowing on a link-kind eye's rings — by neighbour kind, by the
    ``SPACE:`` tag axis and/or by arbitrary tags
    (``fisheye-everywhere.md`` in-scope 1, gr605669), so e.g. repo-dev and
    research neighbourhoods — or one task's scratch — can be shown apart.
    ``None`` on an axis leaves it open; ``spaces`` drops every neighbour
    carrying no ``SPACE:`` tag (the axis is a partition); ``tags`` drops
    every neighbour not carrying *all* the listed tags (the AND of
    ``search(tags=[…])`` — the ``scratch-for:td<N>`` owner tag that
    partitions ``SPACE:scratch`` by task). The focus itself always
    renders; the tree eyes (reading order, not link edges) have no ring
    to narrow, and a skill eye's wikilink ring narrows only on
    ``kinds`` — a file carries no ``SPACE:`` or open tags, so either of
    those filters empties it.
    """

    kinds: frozenset[str] | None = None
    spaces: frozenset[str] | None = None
    tags: frozenset[str] | None = None

    @classmethod
    def parse(cls, raw: Any) -> RingFilter | None:
        """``ring=``'s wire form → a :class:`RingFilter`: ``None``, an
        existing ``RingFilter``, or a dict ``{"kinds": <csv|list>,
        "space": <csv|list>, "tags": <csv|list>}`` (``space`` values may
        carry or omit the ``SPACE:`` prefix; ``tags`` entries are tag
        spellings like ``scratch-for:td575121``, canonicalised by
        :meth:`Tag.parse` — open tags fold lowercase as stored). Raises
        ``ValueError`` on a non-dict or an unknown kind — the same error
        channel as an unknown rung."""
        if raw is None or isinstance(raw, cls):
            return raw
        if not isinstance(raw, dict):
            raise ValueError(
                f"eye: ring= takes a dict like {{'kinds': 'memory', "
                f"'space': 'repo-dev'}}, got {raw!r}"
            )
        kinds = _csv_set(raw.get("kinds"))
        spaces = _csv_set(raw.get("space"))
        tags = _csv_set(raw.get("tags"))
        bad_kinds = [k for k in kinds or () if not handle_registry.is_known_kind(k)]
        if bad_kinds:
            raise ValueError(f"eye: unknown ring kind(s) {bad_kinds!r}")
        normed = (
            frozenset(
                v[len("SPACE:") :] if v.upper().startswith("SPACE:") else v
                for v in spaces
            )
            if spaces is not None
            else None
        )
        normed_tags = (
            frozenset(_canon_tag(v) for v in tags) if tags is not None else None
        )
        return cls(kinds=kinds, spaces=normed, tags=normed_tags)


def _canon_tag(value: str) -> str:
    """A tag spelling → the canonical string a ref's tags are compared
    against: ``SPACE:scratch`` stays ``SPACE:scratch``; an open tag like
    ``scratch-for:TD575121`` folds to ``scratch-for:td575121``, the form
    :meth:`Tag.open` stores."""
    t = Tag.parse(str(value))
    if t.namespace == "closed":
        return f"{t.prefix}:{t.value}"
    return t.value


def _csv_set(raw: Any) -> frozenset[str] | None:
    """``<csv>`` or a list/tuple/set of values → a frozenset, ``None`` when
    absent or empty."""
    if raw is None:
        return None
    vals = (
        raw if isinstance(raw, (list, tuple, set, frozenset)) else str(raw).split(",")
    )
    out = frozenset(str(v).strip() for v in vals if str(v).strip())
    return out or None


def render_eye(
    # store stays Any: tests pass a hand-rolled fake narrower than Store
    # (test_skill_eye_* pass None for the skill-eye path, which never
    # touches store)
    store: Any,
    handle: str,
    extent: Extent | str | int,
    *,
    q: str | None = None,
    ring: RingFilter | dict[str, Any] | None = None,
    corpus: dict[str, str] | None = None,
) -> str:
    """Render one eye by its kind's neighborhood strategy. Raises ``ValueError``
    if the handle does not resolve to a live ref/chunk, or asks a rung its
    kind does not have.

    ``extent`` is a ladder rung, optionally suffixed ``+recall``
    (``fisheye+1hop+recall``); a bare ``+recall`` is ``fisheye+1hop+recall``.
    ``q='<kind>:<label>'`` at ``fisheye+2hop`` expands one second-hop group
    (:func:`_second_hop`); ``q='<label>'`` (no colon) at ``fisheye+1hop`` or
    above lists one first-hop group uncapped (:func:`_expand_first_hop`) — the
    call a ``… +N more`` line carries. ``ring`` narrows every ring a link or
    doc eye renders (first hop, second hop, recall) by neighbour kind,
    ``SPACE:`` tag and/or arbitrary tags (:class:`RingFilter`). ``corpus``
    is consulted only by ``sk:`` handles: a ``<root>/<slug>`` id's worktree
    corpus (``{slug: raw}``) resolved by ``SkillHandler.eye`` (gr541511) —
    without it a ``/`` in the handle stays one unresolvable slug."""
    ext, recall = parse_extent(extent)
    filt = RingFilter.parse(ring)
    if q is not None and (ext < Extent.HOP1 or (ext < Extent.HOP2 and ":" in q)):
        raise ValueError(
            "eye: q='<label>' lists one first-hop group at fisheye+1hop; "
            "q='<kind>:<label>' expands a second-hop group at fisheye+2hop"
        )
    if handle.startswith(_SKILL_HANDLE_PREFIX):
        return _render_skill_eye(handle, ext, expand=q, ring=filt, corpus=corpus)
    parsed = handle_registry.parse(handle)
    if parsed is None:
        raise ValueError(f"eye: unresolvable handle {handle!r}")
    kind, is_chunk, pk = parsed
    if kind in _TREE_KINDS:
        if ext > Extent.HOP1 or recall:
            raise ValueError(
                f"eye: {kind} sections stop at fisheye+1hop — the reference "
                "ring's entries are refs; fisheye one of those to walk further"
            )
        from precis.utils.fisheye import render_fisheye

        return render_fisheye(store, kind=kind, handle=handle, extent=ext)
    notice = ""
    if kind in _CACHE_EYE_KINDS and not is_chunk:
        cached = store.get_cache_entry_by_ref_id(kind=kind, ref_id=pk)
        if cached is not None:
            ref, cache = cached
            withhold, notice = cache_body_notice(cache.meta)
            if withhold:
                head = _head(ref, kind, _head_chips(store, ref, kind))
                sections = _rings(
                    store,
                    ref.id,
                    kind,
                    ext,
                    recall=False,
                    expand=q,
                    ring=filt,
                    handle=handle,
                )
                return "\n\n".join([head, notice, *sections])
    if kind in _DOC_KINDS or (kind == "quest" and is_chunk):
        body = _render_doc_eye(
            store,
            handle,
            kind,
            ext,
            is_chunk=is_chunk,
            recall=recall,
            expand=q,
            ring=filt,
        )
    else:
        body = _render_note_eye(
            store, handle, kind, ext, recall=recall, expand=q, ring=filt
        )
    return f"{notice}\n\n{body}" if notice else body


#: The suffix that adds the similarity rung to any extent.
RECALL_SUFFIX = "+recall"


def parse_extent(extent: Extent | str | int) -> tuple[Extent, bool]:
    """``(rung, recall)`` from an extent value — the ladder rung plus whether
    the ``+recall`` suffix was given. A bare ``+recall`` sits on top of
    ``fisheye+1hop``: recall without the edges it complements reads as if
    similarity were the neighbourhood. Raises ``ValueError`` on an unknown
    rung, like :meth:`Extent.parse`."""
    recall = isinstance(extent, str) and extent.strip().lower().endswith(RECALL_SUFFIX)
    rung: Extent | str | int = extent
    if recall:
        rung = str(extent).strip()[: -len(RECALL_SUFFIX)] or Extent.HOP1
    try:
        ext = Extent.parse(rung)
    except (KeyError, ValueError) as e:
        raise ValueError(f"eye: unknown extent {extent!r}") from e
    return _apply_bench_switches(ext, recall)


def _apply_bench_switches(ext: Extent, recall: bool) -> tuple[Extent, bool]:
    """The memory-ablation switches (``precis.bench.switches``) on a parsed
    extent. Every eye render funnels through :func:`parse_extent`, so this
    is the one place the ladder's layers are cut: a ``kwd`` / ``summary``
    rung that is switched off is refused (the harness must not read a rung
    the arm removed), any ``fisheye*`` rung collapses to ``verbatim`` — so
    :func:`_rings` never fetches a hop — and ``+recall`` is dropped, so
    :func:`_recall` never runs its embedding search. All-on changes nothing.
    """
    from precis.bench import switches as bench_switches

    sw = bench_switches.current()
    if sw.all_on:
        return ext, recall
    if (ext is Extent.TOC and not sw.kwd) or (ext is Extent.SUMMARY and not sw.summary):
        raise BadInput(
            f"eye: the {ext.label!r} rung is switched off for this server "
            f"({bench_switches.ENV_VAR})",
            next="extent='verbatim' reads the node whole",
        )
    if not sw.fisheye and ext > Extent.FULL:
        ext = Extent.FULL
    return ext, recall and sw.recall


# ── shared helpers ───────────────────────────────────────────────────


def _resolve_ref(store: Store, handle: str) -> Any:
    r = store.resolve_handle(handle)
    if r is None:
        return None
    rid = int(r.ref_id)
    return store.fetch_refs_by_ids([rid]).get(rid)


def _mirror_name(ref: Any) -> str:
    """``meta.file_mirror.filename`` of a mirrored repo-dev memory, else ''."""
    mirror = (getattr(ref, "meta", None) or {}).get("file_mirror")
    name = mirror.get("filename") if isinstance(mirror, dict) else None
    return name if isinstance(name, str) else ""


def _handle_with_file(kind: str, ref: Any, ref_id: int) -> str:
    """The handle, with the mirror filename beside it when the ref has one:
    ``me4641 (worker_busy_vs_starved_diagnosis.md)``. A code-less kind
    (``handle_registry.CODELESS_KINDS``: calc, math, …)
    is addressed by ``<kind>:<slug>``, the form ``get`` resolves, so a memory
    whose ring cites a codeless cache renders instead of raising
    (gr476896)."""
    hid = handle_registry.try_format(kind, ref_id)
    if hid is None:
        hid = f"{kind}:{getattr(ref, 'slug', None) or ref_id}"
    name = _mirror_name(ref)
    return f"{hid} ({name})" if name else hid


def _head(ref: Any, kind: str, chips: str = "") -> str:
    hid = _handle_with_file(kind, ref, int(ref.id))
    title = " ".join((getattr(ref, "title", None) or "").split())
    head = f"{hid} [{kind}] {title}".rstrip()
    return f"{head}  {chips}" if chips else head


def _head_chips(store: Any, ref: Any, kind: str) -> str:
    """The focus ref's chips for its ``_head`` line — its tag chips (same
    helper and order as the row chips, wider cap since it renders once)
    plus the age/read chip (gr524009)."""
    from precis.utils import tag_chips

    ref_id = int(ref.id)
    tags = tag_chips.chips_bulk(store, {ref_id: kind}, cap=tag_chips.HEAD_CHIP_CAP).get(
        ref_id, ""
    )
    return f"{tags} {_read_chip(store, ref)}".strip()


def _coarse_age(at: Any) -> str:
    """``-10d`` / ``-4h`` / ``-2mo`` — a coarse UTC-relative age in the eye
    chips' ``-N<u>`` form (gr524009): seconds under a minute, then
    m/h/d/mo/y."""
    s = max(0, int((datetime.now(UTC) - at.astimezone(UTC)).total_seconds()))
    if s < 60:
        return f"-{s}s"
    if s < 3600:
        return f"-{s // 60}m"
    if s < 86400:
        return f"-{s // 3600}h"
    if s < 30 * 86400:
        return f"-{s // 86400}d"
    if s < 365 * 86400:
        return f"-{s // (30 * 86400)}mo"
    return f"-{s // (365 * 86400)}y"


def _read_chip(store: Any, ref: Any) -> str:
    """``[created -10d · edited -2d · read 12× (3 human) · last -4h]`` —
    the focus header's age/read chip (gr524009). ``created``/``edited``
    come from the ref row (``edited`` only when its coarse age differs
    from ``created``'s — the "much later" case); the read count and
    ``last`` come from ``ref_reads``. A failed read (pre-0261 schema)
    drops the whole chip; a never-read ref shows age only."""
    created = getattr(ref, "created_at", None)
    if created is None:
        return ""
    try:
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT n_agent + n_human, n_human, "
                "GREATEST(last_agent_at, last_human_at) "
                "FROM ref_reads WHERE ref_id = %s",
                (int(ref.id),),
            ).fetchone()
    except Exception:
        log.debug("ref_reads chip read failed", exc_info=True)
        return ""
    parts = [f"created {_coarse_age(created)}"]
    updated = getattr(ref, "updated_at", None)
    if updated is not None and _coarse_age(updated) != _coarse_age(created):
        parts.append(f"edited {_coarse_age(updated)}")
    if row is not None:
        n_human = int(row[1])
        read = f"read {int(row[0])}×"
        if n_human:
            read += f" ({n_human} human)"
        parts.append(read)
        if row[2] is not None:
            parts.append(f"last {_coarse_age(row[2])}")
    return f"[{' · '.join(parts)}]"


def _row_age(ref: Any) -> str:
    """``-10d`` (+`` · edited -2d`` when the edit's coarse age differs) —
    the age-only chip a ring row carries (gr524009: read counts stay on
    the header, not on every neighbour label)."""
    created = getattr(ref, "created_at", None)
    if created is None:
        return ""
    age = _coarse_age(created)
    updated = getattr(ref, "updated_at", None)
    if updated is not None and _coarse_age(updated) != age:
        return f"{age} · edited {_coarse_age(updated)}"
    return age


def _cap(text: str, cap: int) -> str:
    t = (text or "").strip()
    return t if len(t) <= cap else t[: cap - 1].rstrip() + "…"


# ── skill kind: file-backed, verbatim + the wikilink ring ─────────────

#: The labels a skill eye's ring renders. A skill carries no stored edges
#: (the gr572706 ruling: no link rows for file-backed kinds) — its ring is
#: derived from ``[[slug]]`` wikilinks via the shared
#: :class:`~precis.skill_index.SkillGraph`: ``see-also`` the links the file
#: wrote, ``see-also-by`` the skills linking in. The ingest gate
#: hard-fails a dangling wikilink, so every row below resolves.
_SKILL_OUT_LABEL = "see-also"
_SKILL_IN_LABEL = "see-also-by"


def _skill_link_groups(slug: str) -> dict[str, tuple[str, ...]]:
    """``{label: (slugs,)}`` — ``slug``'s wikilink edges by direction.

    Under a read connection a ``scope: write`` neighbour drops out, same
    as the served footer's ``linked:`` line (gr512233): following the
    pointer would only serve the stub.
    """
    from precis.handlers.skill import _get_skill_graph, _skill_is_write_only
    from precis.runtime.scope import current_scope

    graph = _get_skill_graph()
    groups = {
        _SKILL_OUT_LABEL: tuple(graph.outbound.get(slug, ())),
        _SKILL_IN_LABEL: tuple(graph.inbound.get(slug, ())),
    }
    if current_scope() == "read":
        groups = {
            label: tuple(s for s in slugs if not _skill_is_write_only(s))
            for label, slugs in groups.items()
        }
    return groups


def _skill_row(slug: str) -> str:
    """One ring row: ``sk:<slug> — <title>`` (title capped like any
    neighbour's)."""
    from precis.handlers.skill import _skill_title

    title = _cap(" ".join((_skill_title(slug) or "").split()), _NEIGHBOR_TITLE_CAP)
    handle = f"{_SKILL_HANDLE_PREFIX}{slug}"
    return f"{handle} — {title}" if title else handle


def _skill_first_hop(slug: str, groups: dict[str, tuple[str, ...]]) -> str:
    """``— linked (1 hop) —`` over the wikilink groups in the link-kind
    shape — a single-member group inline, a larger one a capped block
    with a ``… +N more`` line naming the ``q='<label>'`` expansion call."""
    lines = ["— linked (1 hop) —"]
    for label in (_SKILL_OUT_LABEL, _SKILL_IN_LABEL):
        slugs = groups.get(label, ())
        if not slugs:
            continue
        if len(slugs) == 1:
            lines.append(f"  {label}: {_skill_row(slugs[0])}")
            continue
        lines.append(f"  {label} ({len(slugs)}):")
        lines.extend(f"    {_skill_row(s)}" for s in slugs[:_NEIGHBOR_GROUP_CAP])
        if len(slugs) > _NEIGHBOR_GROUP_CAP:
            lines.append(
                f"    … +{len(slugs) - _NEIGHBOR_GROUP_CAP} more · "
                f"{render_verb('get', 'skill', id=slug, extent='fisheye+1hop', q=label)}"
            )
    return "\n".join(lines) if len(lines) > 1 else ""


def _skill_expand_first_hop(label: str, groups: dict[str, tuple[str, ...]]) -> str:
    """One first-hop label's members, uncapped — the skill eye's
    ``q='<label>'`` expansion (:func:`_expand_first_hop`'s shape)."""
    slugs = groups.get(label, ())
    if not slugs:
        known = ", ".join(lab for lab, s in groups.items() if s) or "none"
        raise ValueError(f"eye: no first-hop group {label!r}; groups here: {known}")
    lines = [f"— linked (1 hop) · {label} ({len(slugs)}) —"]
    lines.extend(f"    {_skill_row(s)}" for s in slugs)
    return "\n".join(lines)


def _skill_second_hop(
    slug: str, groups: dict[str, tuple[str, ...]]
) -> dict[str, tuple[str, ...]]:
    """``{label: (slugs,)}`` — what the first-hop neighbours link to, the
    same labels read from the neighbour's side, minus the focus and the
    ring itself (:func:`_second_hop`'s grouping)."""
    first = {s for slugs in groups.values() for s in slugs}
    out: dict[str, set[str]] = {_SKILL_OUT_LABEL: set(), _SKILL_IN_LABEL: set()}
    for neighbour in first:
        for label, slugs in _skill_link_groups(neighbour).items():
            out[label].update(s for s in slugs if s != slug and s not in first)
    return {label: tuple(sorted(ids)) for label, ids in out.items() if ids}


def _skill_render_second_hop(second: dict[str, tuple[str, ...]], n_first: int) -> str:
    """The second hop as counts per label, in the link-kind shape."""
    lines = [
        f"— second hop ({n_first} neighbours out; counts — "
        "expand one with q='skill:<label>') —"
    ]
    for label in (_SKILL_OUT_LABEL, _SKILL_IN_LABEL):
        if slugs := second.get(label):
            lines.append(f"  {len(slugs)} skill via {label}")
    return "\n".join(lines)


def _skill_expand_second_hop(expand: str, second: dict[str, tuple[str, ...]]) -> str:
    """One second-hop group's members — ``q='skill:<label>'``, the
    ``<kind>:<label>`` grammar the link kinds use."""
    kind, _, label = expand.partition(":")
    slugs = second.get(label.strip()) if kind.strip() == "skill" else ()
    if not slugs:
        known = (
            ", ".join(f"skill:{lab}" for lab, s in sorted(second.items()) if s)
            or "none"
        )
        raise ValueError(f"eye: no second-hop group {expand!r}; groups here: {known}")
    lines = [f"— second hop: {len(slugs)} skill via {label.strip()} —"]
    lines.extend(f"    {_skill_row(s)}" for s in slugs)
    return "\n".join(lines)


def _skill_synopsis(text: str) -> str:
    """A skill's one-line gloss: its front-matter ``summary:``, else the
    first non-heading content line (gr568475 — the ``summary`` eye rung
    renders the node alone, and a skill's own summary field is the honest
    gloss of it)."""
    from precis.skill_index.chunker import _extract_front_matter_questions

    summary, _answers = _extract_front_matter_questions(text)
    if summary:
        return " ".join(summary.split())
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and stripped != "---":
            return " ".join(stripped.split())
    return ""


def _section_synopsis(chunk_text: str) -> str:
    """A section's one-line gloss — its first non-heading content line,
    collapsed. Heading lines carry no information a ``~N`` row doesn't."""
    for line in chunk_text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return _cap(" ".join(stripped.split()), _CHUNK_SUMMARY_CAP)
    return ""


#: Most sections a whole-skill eye's map lists — the doc-eye cluster cap's
#: twin; the tail folds into a ``+N more`` line, never a page (gr568475).
_MAP_SECTION_CAP = 20


def _skill_section_map(slug: str, text: str) -> str:
    """A whole-skill eye's ``fisheye`` body: the section map — one ``~N``
    row per H2 section (heading, targeting questions, size), never verbatim
    body text. Shares its row computation with the index-first whole-skill
    serve (:func:`precis.handlers.skill._skill_section_rows`), so a row that
    appears on either surface reads the same. Drill a section by focusing
    ``sk:<slug>~N`` or a plain ``get(kind='skill', id='<slug>~N')``."""
    from precis.handlers.skill import _skill_section_rows

    rows, loose = _skill_section_rows(slug, text)
    shown = rows[:_MAP_SECTION_CAP]
    lines = [
        f"— {len(rows)} sections (drill: {render_verb('get', 'skill', id=f'{slug}~N')} "
        f"or focus sk:{slug}~N) —"
    ]
    if loose:
        lines.append(f"  questions: {_cap(' · '.join(loose), _CHUNK_SUMMARY_CAP)}")
    for r in shown:
        label = r["heading"]
        if r["answers"]:
            label = f"{label} — {r['answers']}"
        row = f"  · {r['section']}  {_cap(label, _CHUNK_SUMMARY_CAP)}"
        lines.append(f"{row} · {r['size']}" if r["size"] else row)
    if len(rows) > len(shown):
        lines.append(f"  +{len(rows) - len(shown)} more sections")
    return "\n".join(lines)


@dataclass(frozen=True)
class _SkillEyeSection:
    """One H2 section of a skill, adapted to the tree-kind eye's
    :class:`~precis.utils.fisheye._Chunk` protocol (gr568475) — the
    ``chunk_by_h2`` list becomes a flat reading order (depth 0, no
    parents), addressed by its ``~N`` selector in ``dc`` and by
    ``sk:<slug>~N`` in ``handle``."""

    chunk_id: int
    ref_id: int
    handle: str
    chunk_kind: str
    text: str
    parent_chunk_id: int | None
    depth: int
    dc: str


def _skill_ring_sections(
    slug: str, ext: Extent, *, expand: str | None, ring: RingFilter | None
) -> list[str]:
    """The skill eye's hop sections in the link-kind shape — factored out
    of the whole-skill and section eyes so both render the identical
    wikilink ring, second hop and ``q=`` expansions. ``ring=`` narrows
    like on any eye: a kinds filter without 'skill' empties the ring; a
    space or tags filter always does — a file carries no tags."""
    if ring is not None and (
        (ring.kinds is not None and "skill" not in ring.kinds)
        or ring.spaces is not None
        or ring.tags is not None
    ):
        groups: dict[str, tuple[str, ...]] = {}
    else:
        groups = {
            label: slugs for label, slugs in _skill_link_groups(slug).items() if slugs
        }

    sections: list[str] = []
    first_hop_label = expand if expand is not None and ":" not in expand else None
    if first_hop_label is not None:
        sections.append(_skill_expand_first_hop(first_hop_label, groups))
    elif expand is None:
        first = _skill_first_hop(slug, groups)
        sections.append(
            first or "no linked skills — no [[slug]] edges in either direction"
        )
    if ext >= Extent.HOP2 and first_hop_label is None:
        second = _skill_second_hop(slug, groups)
        if expand is not None:
            sections.append(_skill_expand_second_hop(expand, second))
        elif second:
            sections.append(
                _skill_render_second_hop(second, sum(len(s) for s in groups.values()))
            )
    return sections


def _render_skill_eye(
    handle: str,
    ext: Extent,
    *,
    expand: str | None = None,
    ring: RingFilter | None = None,
    corpus: dict[str, str] | None = None,
) -> str:
    """A skill eye (``sk:<slug>`` or ``sk:<slug>~N``): file-backed, so it
    renders straight from the skill corpus via ``handlers.skill``'s own
    accessors — the same ones ``SkillHandler.get`` uses — rather than a
    store round trip.

    A skill is an H2 tree, so since gr568475 the ladder is the tree-kind
    one, not a bookmark-or-body special case. A **section eye**
    (``sk:<slug>~N``) focuses one section and renders through the shared
    spatial span (:func:`precis.utils.fisheye.render_fisheye_span` over a
    ``chunk_by_h2`` adapter): ``kwd`` a one-line bookmark, ``summary`` the
    section gloss, ``verbatim`` the section text, ``fisheye`` the verbatim
    center over a graduated neighbourhood of sections. A **whole-skill
    eye** renders the node alone at the content rungs (``kwd`` a bookmark,
    ``summary`` the front-matter synopsis, ``verbatim`` the body) and the
    **section map** — one ``~N`` row per section, never a page — at
    ``fisheye`` and up. The *link* ring belongs to the skill, not one
    section: ``fisheye+1hop`` (on either eye) appends the derived
    ``[[slug]]`` wikilinks (gr572706), ``fisheye+2hop`` the second hop as
    counts, and ``q='<label>'`` / ``q='skill:<label>'`` expand one group —
    the same grammar a link-kind eye takes. Wikilinks in a verbatim body
    render expanded like the whole-skill serve.

    The eye honours the serve's two resolutions and its scope fence
    (gr568808 review): a ``<root>/<slug>`` handle renders the worktree
    corpus ``SkillHandler.eye`` resolved for it (gr541511 — never a
    silent repoint at the packaged corpus: without ``corpus`` a ``/``
    stays one unresolvable slug); a served alias resolves through
    ``_serve_fallback`` like ``get`` (gr338442 / gr524267); and the
    gr512233 fence applies before any section selection — a
    ``scope: write`` skill stubs under a read connection on every rung
    above the bookmark, and ``scope_render`` runs in BOTH scopes (read
    drops a ``{write}`` section's body to its pointer, write strips the
    markers), so the ladder reads exactly the text ``get`` serves and a
    ``~N`` handle names the same section either way."""
    from precis.handlers.skill import (
        _expand_wikilinks,
        _load_skill,
        _serve_fallback,
        _skill_is_write_only,
        _skill_title,
        _skill_title_in,
        _write_only_stub,
    )
    from precis.runtime.scope import current_scope
    from precis.skill_index.chunker import chunk_by_h2
    from precis.utils.fisheye import render_fisheye_span
    from precis.utils.skill_scope import render as scope_render
    from precis.utils.skill_scope import strip_heading_mark

    raw = handle[len(_SKILL_HANDLE_PREFIX) :]
    slug, sep, sel = raw.partition("~")
    root = ""
    if corpus is not None and "/" in slug:
        root, _, slug = slug.partition("/")
    display = f"{root}/{slug}" if root else slug
    text = _load_skill(slug, corpus=corpus)
    if text is None:
        alias_target = _serve_fallback(slug, corpus)
        if alias_target is not None:
            slug = alias_target
            display = f"{root}/{slug}" if root else slug
            text = _load_skill(slug, corpus=corpus)
    if text is None:
        raise ValueError(f"eye: no live skill for {handle!r}")
    title = (
        _skill_title_in(corpus, slug) if corpus is not None else _skill_title(slug)
    ) or slug

    conn_scope = current_scope()
    if conn_scope == "read" and _skill_is_write_only(slug, corpus=corpus):
        head = f"{_SKILL_HANDLE_PREFIX}{display} [skill] {title}".rstrip()
        if ext <= Extent.TOC:
            return f"· {head}"
        return f"{head}\n{_write_only_stub(slug, corpus=corpus)}"
    text, _dropped = scope_render(text, conn_scope)

    if sep:
        # Section eye — sk:<slug>~N through the shared tree-kind ladder.
        if not sel.strip().isdigit():
            raise ValueError(
                f"eye: bad skill section selector in {handle!r} — "
                f"expected sk:<slug>~<n>"
            )
        idx = int(sel)
        chunks = chunk_by_h2(text)
        if idx >= len(chunks):
            raise ValueError(
                f"eye: no section ~{idx} on {_SKILL_HANDLE_PREFIX}{display} "
                f"({len(chunks)} section(s): ~0..~{len(chunks) - 1})"
            )
        sections = [
            _SkillEyeSection(
                chunk_id=i,
                ref_id=0,
                handle=f"{_SKILL_HANDLE_PREFIX}{display}~{i}",
                chunk_kind="section",
                text=c.text,
                parent_chunk_id=None,
                depth=0,
                dc=f"{display}~{i}",
            )
            for i, c in enumerate(chunks)
        ]
        views = {s.dc: {"summary": _section_synopsis(s.text)} for s in sections}
        target = sections[idx]
        heading = strip_heading_mark(chunks[idx].heading)
        head = f"{handle} [skill] {heading or title}".rstrip()
        if ext <= Extent.TOC:
            return f"· {head}"

        def _ring() -> str:
            return "\n\n".join(
                _skill_ring_sections(slug, ext, expand=expand, ring=ring)
            )

        block = render_fisheye_span(sections, target, views, ext, ring=_ring)
        return f"{head}\n{block}"

    # Whole-skill eye — the node alone at the content rungs, the section
    # map (never the body) at the neighbourhood rungs.
    head = f"{handle} [skill] {title}".rstrip()
    if ext <= Extent.TOC:
        return f"· {head}"
    if ext is Extent.SUMMARY:
        return f"{head}\n{_cap(_skill_synopsis(text), _SUMMARY_CAP)}"
    if ext is Extent.FULL:
        # The verbatim rung is the one rung that promises the text —
        # and on skill it *is* the complete read: ``extent='verbatim'``
        # replaced ``full=true`` as the canonical full-body spelling
        # (gr568808), so capping it at ``_VERBATIM_CAP`` would break the
        # deprecation's promise. The file's own size gate bounds it.
        return f"{head}\n{_expand_wikilinks(text)}"

    block = f"{head}\n{_skill_section_map(display, text)}"
    if ext < Extent.HOP1:
        return block
    ring_sections = _skill_ring_sections(slug, ext, expand=expand, ring=ring)
    return "\n\n".join([block, *ring_sections])


# ── doc kinds: the keyword-cluster fisheye (paper / patent / web / …) ──


def _chunk_handle(kind: str, block: Any) -> str:
    """The block's universal ``pc<id>`` chunk handle — or, for a doc kind
    whose chunks mint no handle (``web`` / ``youtube``, gr702962: no
    chunk codes until refresh keeps chunk ids stable), the
    ``<ref-handle>~<ord>`` selector that drills the same block."""
    h = handle_registry.try_format(kind, int(block.id), chunk=True)
    if h is not None:
        return h
    return f"{handle_registry.format_handle(kind, int(block.ref_id))}~{block.ord}"


def _preview_text(text: str) -> str:
    """A chunk's text as a one-line preview surface: LaTeX/HTML markup
    folded to its reading form (``<sup>`` author marks, ``$…$`` math and
    split ``|`` cells out — the author-line ``<sup>`` leak of gr520231)
    and emphasis wrappers unwrapped."""
    from precis.utils.text import markup_surface, strip_emphasis

    return strip_emphasis(markup_surface(text))


def _chunk_summary(block: Any) -> str:
    """A one-line summary for a chunk: its KeyBERT keywords, else its first line
    of text cleaned of markup, whitespace-collapsed and capped."""
    kws = block.keywords or []
    if kws:
        return _cap(", ".join(kws), _CHUNK_SUMMARY_CAP)
    return _cap(
        " ".join(_preview_text(getattr(block, "text", "") or "").split()),
        _CHUNK_SUMMARY_CAP,
    )


def _cluster_label(kind: str, bucket: list[Any], kws: list[str]) -> str:
    """One collapsed label line for a cluster — its lead chunk selector
    (``pc<N>``, or ``<ref>~<ord>`` where chunks mint no handle), the span
    size, and the keyword label."""
    lead = _chunk_handle(kind, bucket[0])
    span = f" +{len(bucket) - 1}" if len(bucket) > 1 else ""
    label = ", ".join(kws) or _chunk_summary(bucket[0]) or "…"
    sz = size_cell(sum(len((b.text or "").encode("utf-8")) for b in bucket))
    row = f"  · {lead}{span}  {_cap(label, _CHUNK_SUMMARY_CAP)}"
    return f"{row} · {sz}" if sz else row


def _cluster_map(kind: str, clusters: list[tuple[list[Any], list[str]]]) -> str:
    """A whole-doc eye: the cluster map — one label row per cluster, no
    verbatim text. Drill any cluster by focusing its chunk handle; on a
    doc kind whose chunks mint no handle (``web`` / ``youtube``,
    gr702962) the ``<ref>~<ord>`` rows are plain-get selectors — under
    ``extent=`` they are refused, so the header names the call that
    works (review td707055)."""
    shown = clusters[:_MAP_CLUSTER_CAP]
    if handle_registry.try_format(kind, 0, chunk=True) is not None:
        drill = "focus a chunk handle to open one"
    elif shown:
        drill = f"read a row with {render_verb('get', kind, id=str(_chunk_handle(kind, shown[0][0][0])))}"
    else:
        drill = f"read a row with {render_verb('get', kind, id='<ref>~<ord>')}"
    lines = [f"— {len(clusters)} clusters ({drill}) —"]
    lines.extend(_cluster_label(kind, bucket, kws) for bucket, kws in shown)
    if len(clusters) > len(shown):
        lines.append(f"  +{len(clusters) - len(shown)} more clusters")
    return "\n".join(lines)


def _fisheye_split(
    kind: str,
    clusters: list[tuple[list[Any], list[str]]],
    eye_ord: int | Sequence[int],
    ext: Extent,
    *,
    body_cap: int = _VERBATIM_CAP,
    inline: dict[int | None, str] | None = None,
    shown: set[int] | None = None,
) -> str:
    """A chunk eye: the fisheye *within* its cluster. Other clusters collapse to
    labels; the home cluster splits into before-chunks (summary) / the eye chunk
    (verbatim, or a summary at ``summary``) / after-chunks (summary) — each chunk
    its own ``pc`` handle to drill next.

    ``eye_ord`` may name several chunks — a batch eye's foci on one doc
    (gr659493, :mod:`precis.utils.eye_batch`): every cluster holding one
    opens, showing the union of the foci's windows, so five chunks of one
    paper render as one split rather than five. ``body_cap`` bounds each
    verbatim center (a batch passes a short excerpt cap). ``inline`` maps
    attachment chunk ids to rendered links (whole-record links ride the
    head, not here); ``shown`` records the chunks actually displayed so
    the remaining ring can exclude exactly those attachments."""
    eyes = [eye_ord] if isinstance(eye_ord, int) else list(eye_ord)
    homes = {
        i
        for i, (bucket, _) in enumerate(clusters)
        if bucket and any(bucket[0].ord <= e <= bucket[-1].ord for e in eyes)
    }
    if not homes:  # every eye ord fell outside every cluster — degrade to the map
        return _cluster_map(kind, clusters)
    eye_set = set(eyes)

    lines: list[str] = []
    for home, (home_bucket, kws) in enumerate(clusters):
        if home not in homes:
            lines.append(_cluster_label(kind, home_bucket, kws))
            continue
        lines.append("— cluster —")
        lines.extend(
            _home_window(
                kind,
                home_bucket,
                eyes,
                eye_set,
                ext,
                body_cap=body_cap,
                inline=inline,
                shown=shown,
            )
        )
    return "\n".join(lines)


def _home_window(
    kind: str,
    home_bucket: list[Any],
    eyes: list[int],
    eye_set: set[int],
    ext: Extent,
    *,
    body_cap: int = _VERBATIM_CAP,
    inline: dict[int | None, str] | None = None,
    shown: set[int] | None = None,
) -> list[str]:
    """The opened rows of one home cluster: a forward-biased window around
    each eye in it (their union), the far tail of a big keyword-homogeneous
    section collapsed to ``⋯ N more ⋯``. With inline links, the focus
    leads, followed by its neighbours in reading order."""
    lines: list[str] = []
    shown_orgs: set[int] = set()
    lo_ord, hi_ord = home_bucket[0].ord, home_bucket[-1].ord
    for e in eyes:
        if not lo_ord <= e <= hi_ord:
            continue
        eye_i = next((i for i, b in enumerate(home_bucket) if b.ord == e), 0)
        lo = max(0, eye_i - _HOME_BACK)
        hi = min(len(home_bucket), eye_i + _HOME_FWD + 1)
        shown_orgs.update(range(lo, hi))
    if inline is not None:
        # Attachment-placed links come only from single-focus doc eyes, so
        # the window is contiguous: the focus leads the cluster, followed
        # by its reading-order neighbours, hidden counts at both ends.
        window = sorted(
            shown_orgs, key=lambda j: (home_bucket[j].ord not in eye_set, j)
        )
        first_i = min(shown_orgs) if shown_orgs else 0
        last_i = max(shown_orgs) if shown_orgs else -1
        if first_i > 0:
            lines.append(f"  ⋯ {first_i} more ⋯")
    else:
        window = sorted(shown_orgs)
        first_i, last_i = 0, len(home_bucket) - 1
    prev = first_i - 1
    for j in window:
        if inline is None and j - prev > 1:
            lines.append(f"  ⋯ {j - prev - 1} more ⋯")
        prev = j
        b = home_bucket[j]
        # ``pc<N> ~<ord>`` like the ``#`` chunk-get header — the decimal
        # handle alone hides the block's ``~ord`` selector (gr520328).
        # The ``<ref>~<ord>`` fallback form already carries its ord.
        h = _chunk_handle(kind, b)
        if not h.endswith(f"~{b.ord}"):
            h += f" ~{b.ord}"
        if shown is not None:
            shown.add(int(b.id))
        if inline is not None and lines:
            lines.append("")
        if b.ord in eye_set:
            if ext is Extent.SUMMARY:
                lines.append(f"▸ {h} [{b.chunk_kind}]  {_chunk_summary(b)}")
            else:
                body = _cap(b.text, body_cap)
                total = len((b.text or "").strip())
                if total > body_cap:
                    # The center is the orientation read, capped like every
                    # eye body — name the call that returns it whole, or a
                    # long block's head passes for the block (the marker the
                    # note eye already prints).
                    body += "\n" + _cut_marker(
                        kind, _chunk_handle(kind, b), body_cap, total
                    )
                lines.append(f"▸ {h} [{b.chunk_kind}]\n{body}")
        else:
            sz = size_cell(len((b.text or "").encode("utf-8")))
            row = f"  · {h}  {_chunk_summary(b)}"
            lines.append(f"{row} · {sz}" if sz else row)
        if inline and inline.get(int(b.id)):
            lines.append(inline[int(b.id)])
    if inline is None and prev < len(home_bucket) - 1:
        lines.append(f"  ⋯ {len(home_bucket) - 1 - prev} more ⋯")
    elif inline is not None and last_i < len(home_bucket) - 1:
        lines.append(f"  ⋯ {len(home_bucket) - 1 - last_i} more ⋯")
    return lines


def _inline_links(
    store: Store, ref_id: int, *, ring: RingFilter | None = None
) -> dict[int | None, str]:
    """Stored links grouped by their focus-side attachment (None = whole ref).

    Partition before collapsing neighbours: two chunks citing the same ref
    must each retain their own row. Rendering metadata is fetched once for
    the whole eye rather than running a full ring renderer per attachment.
    """
    hops: dict[int | None, dict[tuple[str, str], list[_RingNeighbour]]] = {}
    _all, refs = _first_hop(store, ref_id, ring=ring, attachments=hops)
    if not hops:
        return {}
    chips = _row_chips(store, refs, ring=ring)
    _entity_row_chips(store, refs, chips, None)
    sizes = {
        rid: size_cell(n)
        for rid, n in store.chunks.stored_body_byte_counts(list(refs)).items()
    }
    kind = _focus_kind(store, ref_id)
    return {
        own: _render_first_hop(
            hop,
            refs,
            chips=chips,
            sizes=sizes,
            more_hint=_more_hint_factory(store, ref_id, hop),
            via_kind=kind,
        )
        for own, hop in hops.items()
    }


def _render_doc_eye(
    store: Store,
    handle: str,
    kind: str,
    ext: Extent,
    *,
    is_chunk: bool,
    recall: bool = False,
    expand: str | None = None,
    ring: RingFilter | None = None,
) -> str:
    """A doc-kind eye (paper / patent / web / …): the dynamic keyword-cluster TOC
    around the eyeball. A whole-doc handle renders the cluster map; a ``pc``
    chunk handle renders the fisheye split within its cluster. At
    ``fisheye+1hop`` stored links sit under their record/chunk attachment;
    only links on undisplayed chunks remain in the separate ring."""
    rh = store.resolve_handle(handle)
    if rh is None:
        raise ValueError(f"eye: no live {kind} for {handle!r}")
    ref_id = int(rh.ref_id)
    ref = store.fetch_refs_by_ids([ref_id]).get(ref_id)
    if ref is None or getattr(ref, "retired_at", None) is not None:
        raise ValueError(f"eye: no live {kind} ref for {handle!r}")
    if ext <= Extent.TOC:
        return _doc_block(store, ref, kind, ext, chunk_ords=[], whole=True)
    inline = (
        _inline_links(store, ref_id, ring=ring)
        if ext >= Extent.HOP1 and expand is None
        else {}
    )
    shown: set[int] = set()
    ords = [int(rh.chunk_ord)] if is_chunk and rh.chunk_ord is not None else []
    block = _doc_block(
        store,
        ref,
        kind,
        ext,
        chunk_ords=ords,
        whole=not ords,
        inline=inline,
        shown=shown,
    )
    # The reference ring is a property of the ref, not its body — an empty
    # paper linked to a note still surfaces that note at fisheye+1hop.
    sections = _rings(
        store,
        ref_id,
        kind,
        ext,
        recall=recall,
        expand=expand,
        ring=ring,
        handle=handle,
        inline_chunks=set(inline) & (shown | {None}),
    )
    return "\n\n".join([block, *sections])


def _doc_block(
    store: Store,
    ref: Any,
    kind: str,
    ext: Extent,
    *,
    chunk_ords: Sequence[int],
    whole: bool,
    body_cap: int = _VERBATIM_CAP,
    inline: dict[int | None, str] | None = None,
    shown: set[int] | None = None,
) -> str:
    """A doc eye's focus block, rings excluded: the head, then the fisheye
    split around ``chunk_ords`` or (no ords) the cluster map. ``whole``
    leads with the abstract — a whole-doc focus; a batch eye
    (:mod:`precis.utils.eye_batch`) passes every chunk focus on one doc
    at once, plus ``whole`` when the record itself was asked for too, and
    a short ``body_cap`` for each verbatim center. ``inline``/``shown``
    position stored links under their attachment (see
    :func:`_render_doc_eye`)."""
    ref_id = int(ref.id)
    head = _head(ref, kind, _head_chips(store, ref, kind))
    if ext <= Extent.TOC:
        return f"· {head}"
    whole_links = inline.get(None) if inline else None
    if whole_links:
        head += "\n\n" + whole_links
    blocks = store.chunks.list_chunks_for_ref(ref_id)
    if not blocks:
        return head  # no body chunks yet — head alone, but the ring still shows
    from precis.utils.toc_db import cluster_blocks

    clusters = cluster_blocks(blocks)
    if chunk_ords:
        body = _fisheye_split(
            kind,
            clusters,
            chunk_ords,
            ext,
            body_cap=body_cap,
            inline=inline,
            shown=shown,
        )
    else:
        body = _cluster_map(kind, clusters)
    if whole:
        lead = _abstract_lead(store, ref, ref_id)
        if lead:
            body = f"{lead}\n\n{body}"
    separator = "\n\n" if whole_links else "\n"
    return f"{head}{separator}{body}"


def _abstract_lead(store: Store, ref: Any, ref_id: int) -> str:
    """The whole-doc eye's lead line: ``meta.abstract`` (JATS-stripped)
    when on file, else the leading body text marked as such — an
    abstract *synthesised* from the chunks is labelled so it never reads
    as the publisher's (gr520232: the fisheye showed no abstract even
    when one was on file)."""
    abstract = (getattr(ref, "meta", None) or {}).get("abstract")
    if abstract:
        from precis.handlers._paper_format import _strip_jats

        return _cap(" ".join(_strip_jats(str(abstract)).split()), _SUMMARY_CAP)
    try:
        preview = store.chunks.abstract_previews([ref_id]).get(ref_id)
    except psycopg.Error:
        log.debug("abstract preview read failed", exc_info=True)
        return ""
    if not preview:
        return ""
    return "Abstract (from body text): " + _cap(
        " ".join(str(preview).split()), _SUMMARY_CAP
    )


# ── link kinds: the note + its link graph (memory / finding / …) ──────


def _ordered_body(store: Store, ref_id: int, *, cap: int) -> tuple[str, int]:
    """``(the ref's body capped, its full length)`` — ord≥0 chunks in order."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT text FROM chunks WHERE ref_id = %s AND ord >= 0 ORDER BY ord",
            (ref_id,),
        ).fetchall()
    body = "\n".join(str(r[0]) for r in rows if r[0]).strip()
    return _cap(body, cap), len(body)


#: Kinds whose ``get`` has a bounded ``view='body'`` — the call the cut
#: marker names for them instead of the bare get, which is no promised
#: route to the whole body (a gripe card clips the body outright; a todo
#: card's comments+links can push it over the fitter's cap — gr554136).
_BODY_VIEW_KINDS: frozenset[str] = frozenset({"gripe", "todo"})


def _cut_marker(kind: str, handle: str, shown: int, total: int) -> str:
    """The line closing a body the eye cut at ``_VERBATIM_CAP``: the call that
    returns it whole, and for a memory the way to stop it recurring."""
    call = (
        f"{render_verb('get', kind, id=handle, view='body')}"
        if kind in _BODY_VIEW_KINDS
        else f"{render_verb('get', kind, id=handle)}"
    )
    line = f"… cut: {shown} of {total} chars — full body: {call}"
    if kind == "memory":
        line += (
            " · split it: home each claim in the memory that owns it "
            '(get {"path": "skill/get", "id": "how-to-split-memory"})'
        )
    return line


def _note_body(store: Store, ref: Any, kind: str, *, cap: int) -> tuple[str, int]:
    """``(the eye's body chunk capped, its full length)``. A quest's chunks
    are its *logbook* — append-only ``quest_log`` entries — so its eye body
    is the one-chunk gist instead: the striving statement + rubric,
    composed from ``refs.title``/``refs.meta`` by
    :func:`precis.handlers.quest.quest_gist` (``fisheye-everywhere.md``
    in-scope 4). Composed, not stored: meta rubric edits can't drift a
    derived gist, and pre-change quests need no backfill.

    A memory renders through the handler's display projection
    (:meth:`precis.handlers.memory.MemoryHandler._display_body`) fed the
    same stored ``memory_body`` chunk the ordinary and ``~body`` reads
    project, so the eye hides the same legacy title echo — the stamped
    decision survives partial edits and metadata-only retitles (gr715698)."""
    from precis.content import core_kind_for

    if core_kind_for(kind):
        from precis.dispatch import Hub

        rows = Hub(store=store).sibling(kind).records(ref.id)
        shown = (rows[0].text or "") if rows else ""
        return (shown if len(shown) <= cap else _cap(shown, cap)), len(shown)
    if kind == "quest":
        from precis.handlers.quest import quest_gist

        gist = quest_gist(ref)
        return _cap(gist, cap), len(gist)
    if kind == "memory":
        # ``_stored_body``, not the ord≥0 join: the stamped
        # ``_memory_body_display`` policy sha-fingerprints the first body
        # chunk alone, so a second body chunk or a ``tag_overflow`` in the
        # join would miss it — resurrecting the hidden lead or eating an
        # authored first line.
        from precis.handlers.memory import MemoryHandler

        shown = MemoryHandler._display_body(
            ref, MemoryHandler._stored_body(store, ref)
        ).strip()
        return _cap(shown, cap), len(shown)
    return _ordered_body(store, int(ref.id), cap=cap)


def _todo_state(store: Store, ref: Any) -> str:
    """``status: <STATUS> · prio: <N>`` for a todo's focal card. Prio is the
    effective sort value: a NULL column rides as the default 5 — the same
    ``COALESCE(prio, 5)`` every todo sort applies — so the line always names
    a number (gr568413), rendered with its ladder name when it has one
    (``5 (normal)``; ``handlers._prio_tag.prio_display``). Neither field
    rides the chip row: ``STATUS:open`` drops there as context-restating
    (the default), and prio is a sort column, never a stored tag —
    ``PRIO:`` spellings split into the column at write time
    (``handlers._prio_tag``)."""
    from precis.handlers._prio_tag import prio_display
    from precis.todo import views

    ref_id = int(ref.id)
    status = views._status_of_many(store, [ref_id]).get(ref_id, "open")
    prio = getattr(ref, "prio", None)
    return f"status: {status} · prio: {prio_display(prio if prio is not None else 5)}"


#: Open memory gripes the focal memory's ``under review:`` line names.
_UNDER_REVIEW_CAP = 3


def _under_review(store: Store, ref_id: int) -> str:
    """``under review: gr12 <title> · gr9 <title>`` — the open gripes that
    raise a concern about this memory (gr657257), so a reader sees the
    gardener has a complaint queued against it. Empty when there are none."""
    from precis.utils.memory_hubs import open_memory_gripes

    gripes = open_memory_gripes(store, [ref_id]).get(ref_id, [])
    if not gripes:
        return ""
    shown = [
        f"gr{gid} {_cap(' '.join(title.split()), 80)}".rstrip()
        for gid, title in gripes[:_UNDER_REVIEW_CAP]
    ]
    more = len(gripes) - len(shown)
    tail = f" · +{more} more" if more > 0 else ""
    return f"under review: {' · '.join(shown)}{tail}"


def _render_note_eye(
    store: Store,
    handle: str,
    kind: str,
    ext: Extent,
    *,
    recall: bool = False,
    expand: str | None = None,
    ring: RingFilter | None = None,
) -> str:
    """A link-kind ref (memory / finding / …): the note at its extent (title →
    gist → body), and at ``fisheye+1hop`` its **link neighborhood** — every ref
    linked to it, *either direction*, with its relation type. For a memory the
    body *is* the note and the links are its point. A todo's focal card also
    carries its workflow state line (:func:`_todo_state`) — STATUS and prio
    are the fields a task handoff reads first, and neither rides the chip
    row. Quest log chunk handles use the document eye instead."""
    ref = _live_note_ref(store, handle, kind)
    block, body = _note_block(store, ref, kind, ext, handles=[handle], recall=recall)
    if ext <= Extent.TOC and not recall:
        return block
    sections = _rings(
        store,
        int(ref.id),
        kind,
        ext,
        recall=recall,
        expand=expand,
        ring=ring,
        body=body if kind == "memory" else "",
        handle=handle,
    )
    return "\n\n".join([block, *sections])


def _live_note_ref(store: Store, handle: str, kind: str) -> Any:
    """The live ref a note-eye handle focuses, read-scope gated for conv."""
    ref = _resolve_ref(store, handle)
    if ref is None or getattr(ref, "retired_at", None) is not None:
        raise ValueError(f"eye: no live {kind} ref for {handle!r}")
    if kind == "conv":
        # The ladder is a conv read like any other (gr555998 follow-up):
        # every conv handle — record ``co<N>`` or chunk ``cc<N>`` —
        # funnels through the note eye, so the bound read scope gates
        # the focus once here, for every rung and every door (handler
        # ``eye``, the ``/eye`` route, the working-set composer). The
        # ``Denied`` propagates beside the eye's ``ValueError``s.
        from precis.handlers.conversation import deny_out_of_scope_conv

        deny_out_of_scope_conv(ref)
    return ref


def _note_block(
    store: Store,
    ref: Any,
    kind: str,
    ext: Extent,
    *,
    handles: Sequence[str],
    recall: bool,
    body_cap: int = _VERBATIM_CAP,
) -> tuple[str, str]:
    """``(focus block, body)`` of a note eye, rings excluded: the head, the
    kind's state lines, then one body per handle — the note body for the
    record, the entry text for a quest log chunk. A batch eye
    (:mod:`precis.utils.eye_batch`) passes every handle it holds on one
    ref, so the head renders once above them, and a short ``body_cap``
    (the verbatim cap above the summary rung; a cut names the full read)."""
    chips = _head_chips(store, ref, kind)
    if ext <= Extent.TOC and not recall:
        return f"· {_head(ref, kind, chips)}", ""
    cap = _SUMMARY_CAP if ext <= Extent.SUMMARY else body_cap
    bodies: list[str] = []
    for handle in handles:
        parsed = handle_registry.parse(handle)
        if kind == "quest" and parsed is not None and parsed[1]:
            text = store.chunks.chunk_text_by_id(parsed[2]) or ""
            one, total = _cap(text, cap), len(text)
        else:
            one, total = _note_body(store, ref, kind, cap=cap)
        if ext > Extent.SUMMARY and total > cap:
            marker = _cut_marker(
                kind,
                handle_registry.format_handle(kind, int(ref.id)),
                cap,
                total,
            )
            one = f"{one}\n{marker}"
        if one not in bodies:
            bodies.append(one)
    body = "\n\n".join(b for b in bodies if b)
    lines = [_head(ref, kind, chips)]
    if kind == "todo":
        lines.append(_todo_state(store, ref))
    if kind == "memory":
        if review := _under_review(store, int(ref.id)):
            lines.append(review)
        # gr634490: the same grounding coverage line the get footer carries,
        # so an eye read never shows a memory's claims as better supported
        # than the ledger has them.
        from precis.graph.garden.grounding import grounding_line

        if ground := grounding_line(store, int(ref.id)):
            lines.append(ground)
    if body:
        lines.append(body)
    return "\n".join(lines), body


#: Per-store cache for :func:`_relation_reading`, dropped with its store.
_RELATION_READING: weakref.WeakKeyDictionary[
    Store, tuple[dict[str, str], frozenset[str]]
] = weakref.WeakKeyDictionary()


def _relation_reading(store: Store) -> tuple[dict[str, str], frozenset[str]]:
    """``(inverse slug by slug, symmetric slugs)`` from the ``relations``
    table, cached per store for its lifetime like
    ``Store.inverse_relation`` — the vocabulary is static once migrations
    have run."""
    cached = _RELATION_READING.get(store)
    if cached is not None:
        return cached
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT slug, inverse_slug, is_symmetric FROM relations"
        ).fetchall()
    reading = (
        {str(r[0]): str(r[1]) for r in rows if r[1] is not None},
        frozenset(str(r[0]) for r in rows if r[2]),
    )
    _RELATION_READING[store] = reading
    return reading


def _as_seen_from_here(
    relation: str,
    *,
    outbound: bool,
    inverses: dict[str, str],
    symmetric: frozenset[str],
) -> str:
    """The label an edge reads with from this ref's side.

    ``links_for`` returns each edge as stored, so the same ``serves`` row is
    "Q serves P" on Q's eye and "P is served by Q" on P's. An outbound edge
    keeps its slug; an inbound one reads as its inverse slug (``served-by``,
    ``part-of``), as itself when the relation is symmetric, and as
    ``<-slug`` when it has neither — the ``<-`` form ``_links_render`` and
    ``search_merge`` already use for an inbound edge with no passive name.
    Without this a quest's ring could not say which quests it serves and
    which serve it (``fisheye-everywhere.md`` AC 2).
    """
    if outbound or relation in symmetric:
        return relation
    return inverses.get(relation) or f"<-{relation}"


@dataclass(frozen=True, slots=True)
class _RingNeighbour:
    """One collapsed ring row: the far ref, how many of the focus's edges
    reach it (parallel chunk-grounded edges — a claim hub's evidence, any
    passage-level fan-in — fold into one row, gr524665), and the far-end
    ``(chunk_id, ord)`` passages those edges arrive at, first-seen order.
    ``edges`` counts every collapsed edge, ref-level ones included.
    ``suspect`` marks a row whose folded edges include one whose stored
    ``asserted_fingerprint`` no longer matches the target's sha
    (:func:`_suspect_edge_keys`, gr568170)."""

    ref_id: int
    edges: int = 1
    passages: tuple[tuple[int, int | None], ...] = ()
    #: The *focus*-side ``(chunk_id, ord)`` passages the folded edges pin
    #: on this ref — ``via pc118 ~12`` on the row (gr627629: a chunk-
    #: grounded rollup named the far passage but hid which of the focus's
    #: own chunks carried the claim). ``()`` for ref-level edges.
    via: tuple[tuple[int, int | None], ...] = ()
    log_entry: tuple[int, str] | None = None
    suspect: bool = False
    #: Distinct non-empty whys across the folded edges, first-seen order
    #: (gr626896 — an edge's why displays where it lists; a ``considered``
    #: edge's is the composed verdict line, :func:`link_why`).
    reasons: tuple[str, ...] = ()
    #: The ``considered`` verdict slug when a folded edge carries one
    #: (gr662069) — what the Considered group counts per verdict.
    verdict: str | None = None


def ring_row_key(n: _RingNeighbour) -> tuple[int, int | None]:
    """A ring row's identity: the far ref, plus the quest log chunk for a
    log-entry row (one quest's entries are separate rows)."""
    return n.ref_id, (n.passages[0][0] if n.log_entry is not None else None)


def _why_parts(why: Any) -> tuple[str | None, str | None]:
    """``(display text, verdict)`` of an edge's why as the bucket carries
    it — a :class:`LinkWhy` from :func:`_edge_reasons_by_id`, or the bare
    ``meta.reason`` string older call paths still pass."""
    if isinstance(why, LinkWhy):
        return (why.text or None), why.verdict
    if isinstance(why, str) and why.strip():
        return why, None
    return None, None


def _link_neighbors(store: Store, ref_id: int) -> str:
    """The ref's one-hop link neighborhood — the ``fisheye+1hop`` layer for a
    non-tree eye. Follows every relation in the ring registry
    (:data:`~precis.utils.refeye.RING_GROUPS`), **both directions**
    (``links_for`` matches either endpoint, incl. chunk-level edges since
    they carry the ref id); the neighbor is the *other* end of each edge,
    labelled as the edge reads from this side (:func:`_as_seen_from_here`).

    Rendered under one heading per ring group, in registry order, then one
    block per label (sorted), each capped at `_NEIGHBOR_GROUP_CAP` live
    neighbours — a claim hub can carry dozens of evidence edges, so this is
    graduated rather than a flat uncapped dump. A truncated block ends with
    a visible ``… +N more`` line (no silent cap); the count is against
    *rendered* (live, non-deleted) neighbours, not raw edges."""
    hop1, refs = _first_hop(store, ref_id)
    return _render_ring(store, ref_id, hop1, refs)


def _render_ring(
    store: Store,
    ref_id: int,
    hop1: dict[tuple[str, str], list[_RingNeighbour]],
    refs: dict[int, Any],
    ring: RingFilter | None = None,
    states: dict[str, str] | None = None,
) -> str:
    """:func:`_render_first_hop` with the hub listing switched on for a
    ``section:index`` memory (its ``contains`` members are not capped)."""
    notes = _hub_member_notes(store, ref_id, hop1, refs)
    # Chips only for the ids the ring prints — ``refs`` holds every
    # fetched neighbour (retired and ring-filtered included).
    chips = _row_chips(
        store,
        {
            n.ref_id: refs[n.ref_id]
            for ns in hop1.values()
            for n in ns
            if n.ref_id in refs
        },
        ring=ring,
    )
    _entity_row_chips(store, refs, chips, states)
    # Row sizes from one grouped read on the ref_body_bytes side table
    # (migration 0266) — a ref with no row yet renders no size; never a
    # body_byte_counts fallback here, a ring isn't page-bounded.
    sizes = {
        rid: size_cell(n)
        for rid, n in store.chunks.stored_body_byte_counts(
            [n.ref_id for ns in hop1.values() for n in ns if n.ref_id in refs]
        ).items()
    }
    return _render_first_hop(
        hop1,
        refs,
        chips=chips,
        sizes=sizes,
        hub_members=notes,
        more_hint=_more_hint_factory(store, ref_id, hop1),
        hub_handle=handle_registry.format_handle("memory", ref_id)
        if notes is not None
        else None,
        via_kind=_focus_kind(store, ref_id),
    )


def _focus_kind(store: Store, ref_id: int) -> str | None:
    """The eye's focus kind — the chunk-code namespace the ``via``
    handles on ring rows resolve in (:data:`_RingNeighbour.via`).
    ``None`` when the focus can't be read, which drops every via tail."""
    focus = store.fetch_refs_by_ids([ref_id]).get(ref_id)
    kind = str(getattr(focus, "kind", "") or "")
    return kind or None


def _entity_handles_for_refs(refs: dict[int, Any]) -> dict[int, str]:
    """Record handles whose identity this surface is allowed to show."""
    return {
        rid: handle
        for rid, ref in refs.items()
        if not _scope_masks(ref)
        and (handle := handle_registry.try_format(str(ref.kind), rid)) is not None
    }


def _entity_row_chips(
    store: Store,
    refs: dict[int, Any],
    chips: dict[int, str],
    states: dict[str, str] | None,
) -> None:
    """Add current state to ring rows; skill/markdown titles are already labels."""
    handles = _entity_handles_for_refs(refs)
    if states is None:
        states = safe_entity_states(store, handles.values())
    for rid, handle in handles.items():
        state = states.get(handle, "")
        if not state or state == " ".join(str(refs[rid].title or "").split()):
            continue
        old = chips.get(rid, "")
        if state not in old:
            chips[rid] = f"{old} · {state}" if old else state


def _row_chips(
    store: Store, refs: Any, *, ring: RingFilter | None = None
) -> dict[int, str]:
    """``{ref id: chips}`` for a page of neighbour rows — one
    ``ref_tags_bulk`` read (:func:`precis.utils.tag_chips.chips_bulk`),
    the ring's ``SPACE:`` values and ``tags`` entries dropped as
    context-restating."""
    from precis.utils import tag_chips

    return tag_chips.chips_bulk(
        store,
        {int(i): str(getattr(r, "kind", "") or "") for i, r in refs.items()},
        ring_spaces=ring.spaces if ring is not None else None,
        ring_tags=ring.tags if ring is not None else None,
    )


def _more_hint_factory(
    store: Store, ref_id: int, hop1: dict[tuple[str, str], list[_RingNeighbour]]
) -> Any:
    """``(label, neighbours) -> ' · get(…) …'`` for a group's ``… +N more``
    line, or ``None`` when no group overflows (no extra queries then).

    The call re-reads the focus with ``q='<label>'``, which lists that whole
    group (:func:`_expand_first_hop`). For a memory whose group members share
    a ``section:<type>`` tag a scoped ``search`` is offered too."""
    if not any(
        len(ns)
        > (_CONSIDERED_ROW_CAP if group == "Considered" else _NEIGHBOR_GROUP_CAP)
        for (group, _label), ns in hop1.items()
    ):
        return None
    focus = store.fetch_refs_by_ids([ref_id]).get(ref_id)
    if focus is None:
        return None
    kind = str(getattr(focus, "kind", "") or "")
    handle = handle_registry.format_handle(kind, ref_id)
    from precis.store._consideration_ops import CONSIDERATION_LEDGER_KINDS

    if kind in CONSIDERATION_LEDGER_KINDS:
        # The scope's own verdicts overflow into their ledger — current
        # verdicts, the reopen queue and the judgment history — not into
        # another ring page (gr662069).
        ledger_hint = f" · {render_verb('get', kind, id=handle, view='considerations')}"
    else:
        ledger_hint = None
    space = None
    if kind == "memory":
        space = next(
            (
                f"SPACE:{v}"
                for ns, v in store.ref_tags_bulk([ref_id]).get(ref_id, [])
                if ns == "SPACE"
            ),
            None,
        )

    def hint(label: str, ns: list[_RingNeighbour]) -> str:
        if label == "considered" and ledger_hint is not None:
            return ledger_hint
        out = (
            f" · {render_verb('get', kind, id=handle, extent='fisheye+1hop', q=label)}"
        )
        if kind == "memory" and label == _HUB_MEMBER_LABEL:
            # a summary node's part-of children: search the subtree itself
            out += f" · or {render_verb('search', 'memory', q='<terms>', under=handle)}"
        elif kind == "memory" and space is not None:
            tagged = store.ref_tags_bulk([n.ref_id for n in ns])
            shared = set.intersection(
                *(
                    {
                        v
                        for _ns, v in tagged.get(o, [])
                        if v.startswith("section:") and v != _HUB_TAG
                    }
                    for o in (n.ref_id for n in ns)
                )
            )
            if shared:
                tags = [space, sorted(shared)[0]]
                out += (
                    f" · or {render_verb('search', 'memory', tags=tags, q='<terms>')}"
                )
        return out

    return hint


#: The tag marking a memory as a subject hub, and the label its members read
#: with from the hub's side (``part-of`` stored on the member, inverse here).
_HUB_TAG = "section:index"
_HUB_MEMBER_LABEL = "contains"
#: Characters of a hub member's hook / first body line kept in its listing.
_HUB_HOOK_CAP = 100
#: Most members a hub's listing renders; the rest sit behind a ``+N more`` line.
_HUB_LIST_CAP = 300


def _is_hub(store: Store, ref_id: int) -> bool:
    """True iff ``ref_id`` is a memory tagged ``section:index``."""
    return ref_id in _hub_ids(store, [ref_id])


def _hub_ids(store: Store, ref_ids: list[int]) -> set[int]:
    """The ``section:index``-tagged memory refs among ``ref_ids`` (one query)."""
    if not ref_ids:
        return set()
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT rt.ref_id FROM ref_tags rt "
                "JOIN tags t ON t.tag_id = rt.tag_id "
                "JOIN refs r ON r.ref_id = rt.ref_id "
                "WHERE rt.ref_id = ANY(%s) AND r.kind = 'memory' "
                "AND t.value = %s",
                (list(ref_ids), _HUB_TAG),
            ).fetchall()
    except Exception:
        log.debug("hub tag read failed", exc_info=True)
        return set()
    return {int(r[0]) for r in rows}


def _hub_member_notes(
    store: Store,
    ref_id: int,
    hop1: dict[tuple[str, str], list[_RingNeighbour]],
    refs: dict[int, Any],
) -> dict[int, str] | None:
    """For a ``section:index`` memory: ``{member id: hook}`` for each live
    ``contains`` neighbour (``meta.hook``, else the body's first line, cut to
    :data:`_HUB_HOOK_CAP`), band-ordered — ACTIVE members head the listing
    (:func:`precis.utils.memory_hubs.band_order`); ``None`` for any other ref."""
    if not any(label == _HUB_MEMBER_LABEL for _g, label in hop1):
        return None
    if not _is_hub(store, ref_id):
        return None
    members = [
        n.ref_id
        for (_g, label), ns in hop1.items()
        if label == _HUB_MEMBER_LABEL
        for n in ns
    ]
    from precis.utils.memory_hubs import band_order

    shown = band_order(store, members)[:_HUB_LIST_CAP]
    masked = {o for o in shown if _scope_masks(refs[o])}
    firsts = _first_body_lines(
        store,
        [
            o
            for o in shown
            if o not in masked
            and not (getattr(refs[o], "meta", None) or {}).get("hook")
        ],
    )
    notes: dict[int, str] = {}
    for oid in shown:
        if oid in masked:
            # A masked member carries no hook — its body first line
            # would be an excerpt leak.
            notes[oid] = ""
            continue
        hook = str(((getattr(refs[oid], "meta", None) or {}).get("hook")) or "")
        hook = " ".join((hook or firsts.get(oid, "")).split())
        if len(hook) > _HUB_HOOK_CAP:
            hook = hook[: _HUB_HOOK_CAP - 1].rstrip() + "…"
        notes[oid] = hook
    return notes


def _first_body_lines(store: Store, ids: list[int]) -> dict[int, str]:
    """``{ref id: first non-blank line of its memory_body chunk}`` in ONE
    query. A failure is logged and reads as no hook, never as a broken render."""
    if not ids:
        return {}
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT ref_id, text FROM chunks WHERE ref_id = ANY(%s) "
                "AND chunk_kind = 'memory_body' AND ord >= 0 ORDER BY ord",
                (list(ids),),
            ).fetchall()
    except Exception:
        log.debug("hub member first-line read failed", exc_info=True)
        return {}
    out: dict[int, str] = {}
    for rid, text in rows:
        if int(rid) in out:
            continue
        out[int(rid)] = next(
            (ln.strip() for ln in str(text or "").splitlines() if ln.strip()), ""
        )
    return out


def _tag_sets(store: Store, ref_ids: Any) -> dict[int, frozenset[str]]:
    """``{ref id: its live tags as canonical strings}`` —
    ``SPACE:scratch``, ``scratch-for:td575121``, ``pinned`` — for many
    refs in one ``ref_tags_bulk`` read; a ref carrying none maps to
    ``frozenset()``. Both ring tag dimensions read this: ``space``
    selects on the ``SPACE:``-prefixed entries (the partition), ``tags``
    requires every listed tag in the set."""
    ids = {int(i) for i in ref_ids}
    if not ids:
        return {}
    tagged = store.ref_tags_bulk(list(ids))
    return {
        rid: frozenset(v if ns in ("OPEN", "FLAG") else f"{ns}:{v}" for ns, v in pairs)
        for rid, pairs in tagged.items()
    }


def _ring_kept(
    store: Store,
    ring: RingFilter,
    refs: dict[int, Any],
    pairs: list[tuple[int, int | None, Any, int | None]],
) -> list[tuple[int, int | None, Any, int | None]]:
    """``pairs`` (``(neighbour ref, far chunk id, meta.reason, own chunk
    id)`` per edge) narrowed by ``ring``: kind from the ref row, tags in
    one bulk read (only when the filter uses a tag dimension)."""
    out = pairs
    if ring.kinds is not None:
        out = [p for p in out if str(getattr(refs[p[0]], "kind", "")) in ring.kinds]
    if ring.spaces is not None or ring.tags is not None:
        tag_of = _tag_sets(store, {p[0] for p in out})
        if ring.spaces is not None:
            want = {f"SPACE:{v}" for v in ring.spaces}
            out = [p for p in out if tag_of.get(p[0], frozenset()) & want]
        if ring.tags is not None:
            out = [p for p in out if ring.tags <= tag_of.get(p[0], frozenset())]
    return out


def _chunk_ords(store: Store, chunk_ids: Any) -> dict[int, int]:
    """``{chunk_id: ord}`` for a set of chunk ids in one query — the
    ``~<ord>`` suffix a collapsed row's ``pc<id>`` handles print. A read
    failure reads as no ords, never a broken render."""
    ids = {int(c) for c in chunk_ids}
    if not ids:
        return {}
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT chunk_id, ord FROM chunks WHERE chunk_id = ANY(%s)",
                (list(ids),),
            ).fetchall()
    except Exception:
        log.debug("ring passage ord read failed", exc_info=True)
        return {}
    return {int(r[0]): int(r[1]) for r in rows}


def _suspect_edge_keys(store: Store, ref_id: int) -> set[tuple[int, int | None]]:
    """``{(other ref, other chunk)}`` for the focus's *suspect* edges —
    ones carrying an ``asserted_fingerprint`` (stamped at link write for
    memory-sourced edges, gr568170) that no longer equals the target's
    current ``precis_target_sha``. Derived lazily here, so a target edit
    never propagates a write back onto its incident edges. The far end
    from this side is the dst of an outbound edge, the src of an inbound
    one — an inbound edge's fingerprint asserts about the focus itself,
    so it shows suspect here too. A read failure reads as no suspects,
    never a broken render."""
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id "
                "FROM links "
                "WHERE (src_ref_id = %s OR dst_ref_id = %s) "
                "  AND meta ? 'asserted_fingerprint' "
                "  AND meta->>'asserted_fingerprint' IS DISTINCT FROM "
                "      precis_target_sha("
                "        CASE WHEN dst_chunk_id IS NULL THEN 'ref' "
                "             ELSE 'chunk' END, "
                "        coalesce(dst_chunk_id, dst_ref_id))",
                (ref_id, ref_id),
            ).fetchall()
    except Exception:
        log.debug("suspect-edge read failed", exc_info=True)
        return set()
    out: set[tuple[int, int | None]] = set()
    for src, sck, dst, dck in rows:
        if int(src) == ref_id:
            out.add((int(dst), int(dck) if dck is not None else None))
        else:
            out.add((int(src), int(sck) if sck is not None else None))
    return out


def _collapse_pairs(
    pairs: list[tuple[int, int | None, Any, int | None]],
    ords: dict[int, int],
    suspect: set[tuple[int, int | None]]
    | frozenset[tuple[int, int | None]] = frozenset(),
) -> list[_RingNeighbour]:
    """``(ref, far chunk, meta.reason, own chunk)`` per edge → one
    :class:`_RingNeighbour` per ref — first-seen order, every edge
    counted, far-end chunks deduped (gr524665: a claim hub's
    ``paper --corroborates--> hub`` fan-in grounds at N chunks
    of one source and must render as one row, not N identical rows), and
    the focus-side chunks deduped the same way into ``via`` (gr627629). A row
    is ``suspect`` when any folded edge's ``(ref, chunk)`` is in
    ``suspect``; its ``reasons`` are the folded edges' distinct non-empty
    whys, first-seen order (gr626896); its ``verdict`` the first
    ``considered`` verdict among them (gr662069)."""
    acc: dict[int, tuple[int, list[int], bool, list[str], str | None, list[int]]] = {}
    order: list[int] = []
    for oid, ck, why, own in pairs:
        slot = acc.get(oid)
        if slot is None:
            acc[oid] = slot = (0, [], False, [], None, [])
            order.append(oid)
        edges, chunks, sus, reasons, verdict, own_chunks = slot
        text, v = _why_parts(why)
        acc[oid] = (
            edges + 1,
            chunks,
            sus or (oid, ck) in suspect,
            reasons,
            verdict or v,
            own_chunks,
        )
        if ck is not None and ck not in chunks:
            chunks.append(ck)
        if own is not None and own not in own_chunks:
            own_chunks.append(own)
        if text is not None and text not in reasons:
            reasons.append(text)
    return [
        _RingNeighbour(
            oid,
            edges=acc[oid][0],
            passages=tuple((c, ords.get(c)) for c in acc[oid][1]),
            suspect=acc[oid][2],
            reasons=tuple(acc[oid][3]),
            verdict=acc[oid][4],
            via=tuple((c, ords.get(c)) for c in acc[oid][5]),
        )
        for oid in order
    ]


def _first_hop(
    store: Store,
    ref_id: int,
    *,
    ring: RingFilter | None = None,
    edges: list[tuple[int, int, Any, int | None, int | None, Any]] | None = None,
    attachments: dict[int | None, dict[tuple[str, str], list[_RingNeighbour]]]
    | None = None,
) -> tuple[dict[tuple[str, str], list[_RingNeighbour]], dict[int, Any]]:
    """``(live neighbours by (ring group, label), the neighbour refs)`` —
    the collected form of :func:`_link_neighbors`, shared with the second
    hop, which walks out from exactly these neighbours. ``ring`` narrows
    the neighbours kept; ``RING_GROUP_KIND_RANK`` then orders each label
    block (Roadmap lists sub-quests before papers).

    The edges come from :meth:`Store.neighbourhood` (the web graph panel's
    read), so both surfaces see one neighbour set: retired far ends and
    self-links dropped, an inbound edge's relation read through the
    ``relations.inverse_slug`` map. The ring keeps its own per-label cap,
    so the read is uncapped here; it is walked oldest link first. Edges
    sharing a far ref collapse to one :class:`_RingNeighbour` carrying the
    count and the far-end chunk ids they ground at. ``edges`` supplies an
    attachment-scoped subset without re-reading the neighbourhood.
    ``attachments`` receives independently collapsed attachment groups, sharing
    the same batched metadata reads as the full hop."""
    by_label = _bucket_edges(
        store, ref_id, _neighbourhood_edges(store, ref_id) if edges is None else edges
    )
    if not by_label:
        return {}, {}
    refs = store.fetch_refs_by_ids(
        {o for pairs in by_label.values() for o, _c, _why, _own in pairs}
    )
    live = {
        key: [p for p in pairs if _live(refs, p[0])] for key, pairs in by_label.items()
    }
    live = {key: pairs for key, pairs in live.items() if pairs}
    if ring is not None:
        live = {
            key: kept
            for key, pairs in live.items()
            if (kept := _ring_kept(store, ring, refs, pairs))
        }
    # ``~<ord>`` suffixes resolve for both ends — the far-end passage
    # handles and the focus-side ``via`` handles (gr627629).
    ords = _chunk_ords(
        store,
        {
            c
            for pairs in live.values()
            for _o, far_c, _why, own_c in pairs
            for c in (far_c, own_c)
            if c is not None
        },
    )
    suspect = _suspect_edge_keys(store, ref_id) if live else set()
    entries = _quest_log_entries(store, ref_id, live, refs)
    if attachments is not None:
        partitioned: dict[
            int | None,
            dict[tuple[str, str], list[tuple[int, int | None, Any, int | None]]],
        ] = {}
        for key, pairs in live.items():
            for pair in pairs:
                partitioned.setdefault(pair[3], {}).setdefault(key, []).append(pair)
        attachments.update(
            {
                own: _collapse_hop(pairs, refs, ords, suspect, entries)
                for own, pairs in partitioned.items()
            }
        )
    return _collapse_hop(live, refs, ords, suspect, entries), refs


def _collapse_hop(
    live: dict[tuple[str, str], list[tuple[int, int | None, Any, int | None]]],
    refs: dict[int, Any],
    ords: dict[int, int],
    suspect: set[tuple[int, int | None]],
    entries: dict[int, tuple[int, str, str]],
) -> dict[tuple[str, str], list[_RingNeighbour]]:
    """Collapse one attachment's rows using metadata shared by the whole eye."""
    out: dict[tuple[str, str], list[_RingNeighbour]] = {}
    for key, pairs in live.items():
        ordinary = []
        seen: set[int] = set()
        for oid, cid, why, own in pairs:
            entry = (
                entries.get(cid) if cid is not None and key[1] == "cited-by" else None
            )
            if entry is None:
                ordinary.append((oid, cid, why, own))
                continue
            if cid in seen:
                continue
            assert cid is not None
            seen.add(cid)
            ord_, section, preview = entry
            label = f"quest log — {section}" if section else "quest log"
            why_text = _why_parts(why)[0]
            out.setdefault((key[0], label), []).append(
                _RingNeighbour(
                    oid,
                    passages=((cid, ord_),),
                    log_entry=(ord_, preview),
                    reasons=(why_text,) if why_text is not None else (),
                )
            )
        if ordinary:
            out.setdefault(key, []).extend(_collapse_pairs(ordinary, ords, suspect))
    for (group, _label), ns in out.items():
        rank = RING_GROUP_KIND_RANK.get(group)
        if rank:
            pri = {k: i for i, k in enumerate(rank)}
            ns.sort(
                key=lambda n: pri.get(
                    str(getattr(refs[n.ref_id], "kind", "")), len(rank)
                )
            )
    return out


def _quest_log_entries(
    store: Store,
    ref_id: int,
    pairs: dict[tuple[str, str], list[tuple[int, int | None, Any, int | None]]],
    refs: dict[int, Any],
) -> dict[int, tuple[int, str, str]]:
    """A structure's incoming log entries, keyed by the linked chunk.

    Keep the stored section (or entry type) verbatim; free prose never
    supplies a category. Read only linked chunks, after ring and scope
    filtering, and use the ordinary ring if this optional read fails.
    """
    ids = {
        cid
        for (_group, label), neighbours in pairs.items()
        if label == "cited-by"
        for oid, cid, _why, _own in neighbours
        if cid is not None
        and str(getattr(refs[oid], "kind", "")) == "quest"
        and not _scope_masks(refs[oid])
    }
    if not ids:
        return {}
    focus = store.fetch_refs_by_ids([ref_id]).get(ref_id)
    if focus is None or focus.kind != "structure":
        return {}
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT chunk_id, ord, meta, text FROM chunks "
                "WHERE chunk_id = ANY(%s) AND chunk_kind = 'quest_log'",
                (list(ids),),
            ).fetchall()
    except Exception:
        log.debug("quest log ring read failed", exc_info=True)
        return {}
    out = {}
    for cid, ord_, meta, text in rows:
        meta = meta or {}
        section = next(
            (
                value.strip()
                for key in ("section", "entry_type")
                if isinstance(value := meta.get(key), str) and value.strip()
            ),
            "",
        )
        out[int(cid)] = (
            int(ord_),
            section,
            _cap(_preview_text(text), _CHUNK_SUMMARY_CAP),
        )
    return out


#: ``cap`` for the ring's :meth:`Store.neighbourhood` read: past any real
#: ref's link count (the ring caps per label at render time), inside int4.
_NBH_UNCAPPED = 1_000_000


def _neighbourhood_edges(
    store: Store, ref_id: int
) -> list[tuple[int, int, Any, int | None, int | None, Any]]:
    """``ref_id``'s live first-hop edges as stored ``(src, dst, relation,
    src_chunk_id, dst_chunk_id, reason)``, oldest link first, read through
    :meth:`Store.neighbourhood` with ``link_ids=True`` so a chunk-grounded
    edge keeps the chunk it grounds at (gr524665) and its ``link_id``
    resolves the edge's ``meta.reason`` (gr626896) in one bulk read.

    ``neighbourhood`` presents an inbound edge under its inverse slug; the
    inverse map is an involution, so mapping it back gives the stored slug
    that :func:`_bucket_edges` labels from this side."""
    focus = store.fetch_refs_by_ids({ref_id}).get(ref_id)
    if focus is None:
        return []
    try:
        nbh = store.neighbourhood(
            str(focus.kind), ref_id, cap=_NBH_UNCAPPED, link_ids=True
        )
    except NotFound:
        return []
    far_of = {
        handle_registry.try_format(n["kind"], n["id"]) or f"{n['kind']}:{n['id']}": n[
            "id"
        ]
        for n in nbh["nodes"]
    }
    reason_of = _edge_reasons_by_id(
        store,
        [int(e["link_id"]) for e in nbh["edges"] if e.get("link_id") is not None],
    )
    inverses, _symmetric = _relation_reading(store)
    edges: list[tuple[int, int, Any, int | None, int | None, Any]] = []
    for e in reversed(nbh["edges"]):
        sck = e.get("src_chunk_id")
        dck = e.get("dst_chunk_id")
        reason = reason_of.get(int(e["link_id"])) if e.get("link_id") else None
        if e["dir"] == "out":
            edges.append((ref_id, int(far_of[e["dst"]]), e["rel"], sck, dck, reason))
        else:
            rel = inverses.get(e["rel"], e["rel"])
            edges.append((int(far_of[e["src"]]), ref_id, rel, sck, dck, reason))
    return edges


def _edge_reasons_by_id(store: Store, link_ids: list[int]) -> dict[int, LinkWhy]:
    """``{link_id: why}`` for the listed edges in one query — the value
    the ring appends to the neighbour row: ``meta.reason`` for a plain
    edge, the composed verdict line for a ``considered`` edge
    (:func:`link_why`, gr662069). A read failure reads as no reasons,
    never a broken render."""
    if not link_ids:
        return {}
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT link_id, meta->>'reason', meta->>'verdict', "
                "meta->>'depth', meta->>'checked_at' FROM links "
                "WHERE link_id = ANY(%s) AND (meta ? 'reason' OR meta ? 'verdict')",
                (link_ids,),
            ).fetchall()
    except Exception:
        log.debug("link reason read failed", exc_info=True)
        return {}
    out: dict[int, LinkWhy] = {}
    for lid, reason, verdict, depth, checked in rows:
        why = link_why(
            {
                "reason": reason,
                "verdict": verdict,
                "depth": depth,
                "checked_at": checked,
            }
        )
        if why is not None:
            out[int(lid)] = why
    return out


def _live(refs: dict[int, Any], oid: int) -> bool:
    r = refs.get(oid)
    return r is not None and getattr(r, "retired_at", None) is None


def _bucket_edges(
    store: Store,
    ref_id: int,
    edges: list[tuple[int, int, Any, int | None, int | None, Any]],
) -> dict[tuple[str, str], list[tuple[int, int | None, Any, int | None]]]:
    """Group ``ref_id``'s ``(src, dst, relation, src_chunk, dst_chunk,
    reason)`` edges by ``(ring group, label as seen from here)``, listing
    the other endpoint of each as ``(ref, far chunk id, meta.reason, own
    chunk id)`` — the chunk the edge grounds at on the neighbour's side,
    the why the row appends (``None`` when the edge carries none), and the
    chunk it pins on the *focus's* side for the ``via`` tail (gr627629).
    Dead ends included; the caller filters by liveness and collapses."""
    inverses, symmetric = _relation_reading(store)
    by_label: dict[tuple[str, str], list[tuple[int, int | None, Any, int | None]]] = {}
    for src, dst, rel, sck, dck, reason in edges:
        group = ring_group(str(rel)) if rel is not None else None
        if group is None:
            continue
        outbound = src == ref_id
        other = dst if outbound else src
        if other == ref_id:
            continue
        other_chunk = dck if outbound else sck
        own_chunk = sck if outbound else dck
        label = _as_seen_from_here(
            str(rel), outbound=outbound, inverses=inverses, symmetric=symmetric
        )
        by_label.setdefault((group, label), []).append(
            (
                other,
                int(other_chunk) if other_chunk is not None else None,
                reason,
                int(own_chunk) if own_chunk is not None else None,
            )
        )
    return by_label


def first_hop_shape(
    store: Store, ref_ids: list[int]
) -> dict[int, tuple[int, int, int]]:
    """What ``fisheye+1hop`` shows of each ref's link ring, in three queries:
    ``{ref id: (live neighbours, largest live label group, dead ends)}``.

    The largest group is what :data:`_NEIGHBOR_GROUP_CAP` truncates; a dead
    end is a ring edge to a retired or missing ref, which the eye hides.
    ``scripts/memory-lint`` reads these from the memory export manifest.
    A ``section:index`` hub lists its ``contains`` members uncapped, so they
    never count toward the largest (truncated) group."""
    if not ref_ids:
        return {}
    hubs = _hub_ids(store, list(ref_ids))
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT src_ref_id, dst_ref_id, relation, src_chunk_id, dst_chunk_id "
            "FROM links "
            "WHERE src_ref_id = ANY(%s) OR dst_ref_id = ANY(%s)",
            (ref_ids, ref_ids),
        ).fetchall()
    wanted = set(ref_ids)
    edges: dict[int, list[tuple[int, int, Any, Any, Any, Any]]] = {
        r: [] for r in ref_ids
    }
    for src, dst, rel, sck, dck in rows:
        for end in {int(src), int(dst)} & wanted:
            edges[end].append((int(src), int(dst), rel, sck, dck, None))
    buckets = {r: _bucket_edges(store, r, e) for r, e in edges.items()}
    others = {
        o
        for b in buckets.values()
        for pairs in b.values()
        for o, _c, _why, _own in pairs
    }
    refs = store.fetch_refs_by_ids(others | {int(src) for src, _d, _r, _s, _k in rows})
    shape: dict[int, tuple[int, int, int]] = {}
    for r, by_label in buckets.items():
        # inbound edges from a retired source are unremovable from this end
        # (the source is Gone), so they are not this ref's dead links
        removable = {dst for src, dst, _rel, _s, _k, _w in edges[r] if src == r}
        orphaned = {
            src
            for src, dst, _rel, _s, _k, _w in edges[r]
            if dst == r and src not in removable and not _live(refs, src)
        }
        # an outbound ``supersedes`` edge to a retired ref is the merge record
        # precis-memory-help prescribes (link supersedes, then delete the old
        # node), not a dead end to repoint
        tombstones = {
            dst
            for src, dst, rel, _s, _k, _w in edges[r]
            if src == r and rel == "supersedes" and not _live(refs, dst)
        }
        live_groups = [
            {o for o, _c, _why, _own in pairs if _live(refs, o)}
            for (_g, label), pairs in by_label.items()
            if not (r in hubs and label == _HUB_MEMBER_LABEL)
        ]
        live_all = [
            {o for o, _c, _why, _own in pairs if _live(refs, o)}
            for pairs in by_label.values()
        ]
        every = {o for pairs in by_label.values() for o, _c, _why, _own in pairs}
        live = set().union(*live_all) if live_all else set()
        shape[r] = (
            len(live),
            max(map(len, live_groups), default=0),
            len(every - live - orphaned - tombstones),
        )
    return shape


#: Most neighbours an expanded first-hop group lists (``q='<label>'``).
_FIRST_HOP_EXPAND_CAP = 500


def _expand_first_hop(
    store: Store,
    ref_id: int,
    hop1: dict[tuple[str, str], list[_RingNeighbour]],
    refs: dict[int, Any],
    label: str,
    ring: RingFilter | None = None,
    states: dict[str, str] | None = None,
) -> str:
    """One first-hop label's live neighbours, uncapped by the ring's per-group
    cap (bounded by :data:`_FIRST_HOP_EXPAND_CAP`). A ``section:index``
    memory's ``contains`` expansion keeps the hub listing's band order."""
    ns = [n for (_g, lab), group_ns in hop1.items() if lab == label for n in group_ns]
    if not ns:
        known = ", ".join(sorted({lab for _g, lab in hop1})) or "none"
        raise ValueError(f"eye: no first-hop group {label!r}; groups here: {known}")
    if label == _HUB_MEMBER_LABEL and _is_hub(store, ref_id):
        from precis.utils.memory_hubs import band_order

        ordered = band_order(store, [n.ref_id for n in ns])
        by_id = {n.ref_id: n for n in ns}
        ns = [by_id[o] for o in ordered]
    chips = _row_chips(
        store, {n.ref_id: refs[n.ref_id] for n in ns if n.ref_id in refs}, ring=ring
    )
    _entity_row_chips(store, refs, chips, states)
    sizes = {
        rid: size_cell(n)
        for rid, n in store.chunks.stored_body_byte_counts(
            [n.ref_id for n in ns if n.ref_id in refs]
        ).items()
    }
    via_kind = _focus_kind(store, ref_id)
    lines = [f"— linked (1 hop) · {label} ({_target_edge_tally(ns)}) —"]
    lines.extend(
        f"    {_ring_row(refs[n.ref_id], n, chips=chips.get(n.ref_id, ''), size=sizes.get(n.ref_id, ''), via_kind=via_kind)}"
        for n in ns[:_FIRST_HOP_EXPAND_CAP]
    )
    if len(ns) > _FIRST_HOP_EXPAND_CAP:
        lines.append(
            f"    … +{len(ns) - _FIRST_HOP_EXPAND_CAP} more · "
            f"showing {_FIRST_HOP_EXPAND_CAP} of {len(ns)}"
        )
    return "\n".join(lines)


def _target_edge_tally(ns: list[_RingNeighbour]) -> str:
    """``T`` targets alone, or ``T targets · E edges`` when parallel edges
    fold into rows — a chunk-pinned fan-in must not read as N distinct
    targets (gr627629)."""
    targets = len(ns)
    edges = sum(n.edges for n in ns)
    if edges == targets:
        return str(targets)
    t = f"{targets} target" + ("s" if targets != 1 else "")
    e = f"{edges} edge" + ("s" if edges != 1 else "")
    return f"{t} · {e}"


def _chunk_handles(chunks: tuple[tuple[int, int | None], ...], kind: str | None) -> str:
    """``pc<id> ~<ord>`` handles joined `` · `` — first few, then
    ``· +N more``. A kind with no chunk code (memory chunks are not
    agent-addressable) drops the handle."""
    if kind is None:
        return ""
    handles: list[str] = []
    for cid, ord_ in chunks:
        h = handle_registry.try_format(kind, cid, chunk=True)
        if h is not None:
            handles.append(f"{h} ~{ord_}" if ord_ is not None else h)
    shown = handles[:_RING_PASSAGE_CAP]
    listed = " · ".join(shown)
    if len(handles) > len(shown):
        listed += f" · +{len(handles) - len(shown)} more"
    return listed


def _passage_suffix(
    n: _RingNeighbour, kind: str, *, via_kind: str | None = None
) -> str:
    """A collapsed row's tail (gr524665): ``  ×N`` when parallel edges folded
    into it, plus the far-end chunk handles those edges ground at —
    ``pc<id> ~<ord>``, the doc eye's form — first few, then ``· +N more``,
    then ``via pc<id> ~<ord>`` naming the *focus's own* chunks the edges
    pin on this side (gr627629). A kind with no chunk code drops the
    handle but keeps the count."""
    listed = _chunk_handles(n.passages, kind)
    via = _chunk_handles(n.via, via_kind)
    via = f" via {via}" if via else ""
    if n.edges > 1:
        return f"  ×{n.edges} ({listed}){via}" if listed else f"  ×{n.edges}{via}"
    return f"  ({listed}){via}" if listed else via


def _ring_row(
    ref: Any,
    n: _RingNeighbour,
    *,
    chips: str = "",
    size: str = "",
    via_kind: str | None = None,
) -> str:
    """One ring row: the neighbour label plus its collapsed-edge tail."""
    from precis.utils.surface_scope import masked_ref_placeholder

    placeholder = masked_ref_placeholder(ref)
    if placeholder is not None:
        # The placeholder carries no passage handles either — a masked
        # neighbour leaks nothing but its existence as a neighbour.
        return placeholder
    if n.log_entry is not None:
        ord_, preview = n.log_entry
        handle = handle_registry.format_handle("quest", n.passages[0][0], chunk=True)
        return f"{handle} ~{ord_} — {preview}"
    row = _neighbor_label(ref, n.ref_id, chips=chips, size=size) + _passage_suffix(
        n, str(getattr(ref, "kind", "") or ""), via_kind=via_kind
    )
    # gr568170: a folded edge whose target moved since it was asserted.
    if n.suspect:
        row += "  · suspect"
    # gr626896: the folded edges' why — ``meta.reason='.'``
    # (reviewed-obvious) prints as a bare period.
    return row + link_reason_suffix(" · ".join(n.reasons))


def _render_first_hop(
    by_label: dict[tuple[str, str], list[_RingNeighbour]],
    refs: dict[int, Any],
    chips: dict[int, str] | None = None,
    sizes: dict[int, str] | None = None,
    hub_members: dict[int, str] | None = None,
    more_hint: Any = None,
    hub_handle: str | None = None,
    via_kind: str | None = None,
    sources: dict[tuple[int, int | None], str] | None = None,
    cap_scale: int = 1,
) -> str:
    """The ``— linked (1 hop) —`` section from the collected first hop.
    ``sources`` (a batch eye's merged ring, :mod:`precis.utils.eye_batch`)
    maps a row's :func:`ring_row_key` to the requested foci that reach it;
    each row then ends ``  ← <foci>``. ``cap_scale`` multiplies the
    per-label row cap (a batch: one cap's worth of rows per focus)."""
    chips = chips or {}
    sizes = sizes or {}
    named = sources or {}

    def src(n: _RingNeighbour) -> str:
        names = named.get(ring_row_key(n))
        return f"  ← {names}" if names else ""

    order = {group: i for i, group in enumerate(RING_GROUPS)}
    lines = ["— linked (1 hop) —"]
    heading = None
    for group, label in sorted(by_label, key=lambda k: (order[k[0]], k[1])):
        live_ids = by_label[(group, label)]
        if group != heading:
            lines.append(f"{group}:")
            heading = group
        if hub_members is not None and label == _HUB_MEMBER_LABEL:
            live = {n.ref_id for n in live_ids}
            by_id = {n.ref_id: n for n in live_ids}
            listed = [o for o in hub_members if o in live]
            if len(live_ids) == 1:
                oid = live_ids[0].ref_id
                hook = hub_members.get(oid, "")
                row = _neighbor_label(
                    refs[oid], oid, chips=chips.get(oid, ""), size=sizes.get(oid, "")
                )
                if by_id[oid].suspect:
                    row += "  · suspect"
                row += link_reason_suffix(" · ".join(by_id[oid].reasons))
                row += src(by_id[oid])
                lines.append(
                    f"  {label}: {row} — {hook}" if hook else f"  {label}: {row}"
                )
            else:
                lines.append(f"  {label} ({len(live_ids)}):")
                for oid in listed:
                    hook = hub_members.get(oid, "")
                    row = _neighbor_label(
                        refs[oid],
                        oid,
                        chips=chips.get(oid, ""),
                        size=sizes.get(oid, ""),
                    )
                    if by_id[oid].suspect:
                        row += "  · suspect"
                    row += link_reason_suffix(" · ".join(by_id[oid].reasons))
                    row += src(by_id[oid])
                    lines.append(f"    {row} — {hook}" if hook else f"    {row}")
                if len(live_ids) > len(listed):
                    lines.append(
                        f"    … +{len(live_ids) - len(listed)} more · "
                        f"{render_verb('get', 'memory', id=str(hub_handle), extent='fisheye+1hop', q=str(label))}"
                    )
            continue
        if len(live_ids) == 1 and live_ids[0].edges == 1:
            n = live_ids[0]
            lines.append(
                f"  {label}: "
                f"{_ring_row(refs[n.ref_id], n, chips=chips.get(n.ref_id, ''), size=sizes.get(n.ref_id, ''), via_kind=via_kind)}"
                f"{src(n)}"
            )
            continue
        # gr662069 / me626853: the scope's judged-out candidates are a
        # count first and a short list second — they never spend the
        # per-group row budget the useful rows get.
        cap = cap_scale * (
            _CONSIDERED_ROW_CAP if group == "Considered" else _NEIGHBOR_GROUP_CAP
        )
        counts = _verdict_counts(live_ids) if group == "Considered" else ""
        # gr627629: targets and edges are different counts — a chunk-
        # pinned fan-in folds into one target row but is still N edges,
        # and the header must say so or "1" reads as a single edge.
        lines.append(
            f"  {label} ({_target_edge_tally(live_ids)}{': ' + counts if counts else ''}):"
        )
        shown = min(cap, len(live_ids))
        for n in live_ids[:shown]:
            lines.append(
                f"    {_ring_row(refs[n.ref_id], n, chips=chips.get(n.ref_id, ''), size=sizes.get(n.ref_id, ''), via_kind=via_kind)}"
                f"{src(n)}"
            )
        if len(live_ids) > cap:
            more = more_hint(label, live_ids) if more_hint is not None else ""
            lines.append(
                f"    … +{len(live_ids) - cap} more{more} · "
                f"showing {shown} of {len(live_ids)}"
            )
    if hub_handle is not None and heading is not None:
        lines.append(
            f"search within: {render_verb('search', 'memory', q='<terms>', under=str(hub_handle))}"
        )
    return "\n".join(lines) if heading is not None else ""


#: Rows the Considered group lists before its ``… +N more`` line — the
#: group is a count first (me626853: negative candidates must not exhaust
#: the useful-row budget); the ledger (``view='considerations'``) is the
#: expansion.
_CONSIDERED_ROW_CAP = 3


def _verdict_counts(ns: list[_RingNeighbour]) -> str:
    """``"4 not useful · 1 uncertain"`` — the Considered group's header
    tally, verdicts in severity order, zero counts omitted."""
    tally = {v: 0 for v in ("not-useful", "uncertain", "useful")}
    for n in ns:
        if n.verdict in tally:
            tally[n.verdict] += 1
    return " · ".join(
        f"{count} {CONSIDERED_VERDICT_LABELS[v]}" for v, count in tally.items() if count
    )


def _neighbor_label(ref: Any, ref_id: int, *, chips: str = "", size: str = "") -> str:
    from precis.utils.surface_scope import masked_ref_placeholder

    placeholder = masked_ref_placeholder(ref)
    if placeholder is not None:
        return placeholder
    oh = _handle_with_file(getattr(ref, "kind", "?"), ref, ref_id)
    title = " ".join((getattr(ref, "title", None) or "").split())
    if getattr(ref, "kind", None) == "part":
        # gr520243: a part with a datasheet brief labels itself by its
        # one-line distillation, not the raw catalog title — a ring that
        # names parts (a todo citing C-numbers) then reads what each is.
        brief = ((getattr(ref, "meta", None) or {}).get("datasheet_facts") or {}).get(
            "brief"
        ) or {}
        one = " ".join(str(brief.get("one_line") or "").split())
        if one:
            title = one
    if len(title) > _NEIGHBOR_TITLE_CAP:
        title = title[: _NEIGHBOR_TITLE_CAP - 1].rstrip() + "…"
    label = f"{oh} — {title}" if title else oh
    age = _row_age(ref)
    if age:
        label = f"{label} · {age}"
    if size:
        label = f"{label} · {size}"
    return f"{label}  {chips}" if chips else label


#: Most ``(kind, label)`` count lines the second hop renders before its
#: overflow line. The second hop is counts, never a list, so its size is
#: bounded by how many distinct (kind, relation) pairs exist, not by edges:
#: a hub with thousands of second-hop edges still renders this many lines.
_SECOND_HOP_LINE_CAP = 24
#: Most refs an expanded second-hop group lists (``q='<kind>:<label>'``).
_SECOND_HOP_EXPAND_CAP = 40
#: Edge rows read for the second hop. A safety bound on one SQL read, not a
#: rendering cap: the counts say "≥" when it is hit.
_SECOND_HOP_ROW_CAP = 20000


def _second_hop(
    store: Store,
    ref_id: int,
    hop1: dict[tuple[str, str], list[_RingNeighbour]],
    *,
    expand: str | None = None,
    ring: RingFilter | None = None,
    body_handles: list[str] | None = None,
    states: dict[str, str] | None = None,
    foci: Collection[int] | None = None,
    expand_how: str = "q='<kind>:<label>'",
) -> str:
    """The ``fisheye+2hop`` layer: what the first-hop neighbours link to.

    Rendered as counts per ``(kind, label)`` — "12 paper via cites" — read
    from the first-hop neighbour's side, excluding the focus itself and refs
    already on the first hop. A list of second-hop refs would grow with the
    graph; counts grow only with the vocabulary, which is what keeps a hub
    with hundreds of second-hop edges inside the response frame
    (``fisheye-everywhere.md`` AC 4).

    ``expand='<kind>:<label>'`` (the eye's ``q=``) lists that one group's
    refs instead, capped. The backlog item asked for ``more()`` to expand a
    group, but ``more()`` only ever paged an over-long body (removed with
    the transport pager) and had no notion of a named group, so the
    expansion is the same call with a filter — decided 2026-10-02.

    ``foci`` widens "the focus itself" to every requested ref of a batch
    eye's merged ring (:mod:`precis.utils.eye_batch`); default
    ``{ref_id}``. ``expand_how`` is the heading's expansion hint — a batch,
    which refuses ``q=``, names the single-id call instead.
    """
    exclude = set(foci) if foci is not None else {ref_id}
    hop1_ids = {n.ref_id for ns in hop1.values() for n in ns}
    if not hop1_ids:
        return ""
    inverses, symmetric = _relation_reading(store)
    from precis.utils.refeye import RING_RELATIONS

    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT l.src_ref_id, l.dst_ref_id, l.relation, "
            "       rs.kind, rs.retired_at IS NULL, rd.kind, rd.retired_at IS NULL "
            "FROM links l "
            "JOIN refs rs ON rs.ref_id = l.src_ref_id "
            "JOIN refs rd ON rd.ref_id = l.dst_ref_id "
            "WHERE (l.src_ref_id = ANY(%s) OR l.dst_ref_id = ANY(%s)) "
            "  AND l.relation = ANY(%s) "
            "LIMIT %s",
            (
                list(hop1_ids),
                list(hop1_ids),
                sorted(RING_RELATIONS),
                _SECOND_HOP_ROW_CAP,
            ),
        ).fetchall()
    groups: dict[tuple[str, str], set[int]] = {}
    for src, dst, rel, src_kind, src_live, dst_kind, dst_live in rows:
        src, dst = int(src), int(dst)
        # Read each edge from the first-hop end. An edge between two
        # first-hop refs, or back to the focus, is already on screen.
        for near, far, far_kind, far_live, outbound in (
            (src, dst, dst_kind, dst_live, True),
            (dst, src, src_kind, src_live, False),
        ):
            if near not in hop1_ids or far in exclude or far in hop1_ids:
                continue
            if not far_live:
                continue
            if (
                ring is not None
                and ring.kinds is not None
                and (str(far_kind) not in ring.kinds)
            ):
                continue
            label = _as_seen_from_here(
                str(rel), outbound=outbound, inverses=inverses, symmetric=symmetric
            )
            groups.setdefault((str(far_kind), label), set()).add(far)
    if (
        ring is not None
        and (ring.spaces is not None or ring.tags is not None)
        and groups
    ):
        tag_of = _tag_sets(store, {o for ids in groups.values() for o in ids})
        if ring.spaces is not None:
            want = {f"SPACE:{v}" for v in ring.spaces}
            groups = {
                key: kept
                for key, ids in groups.items()
                if (kept := {o for o in ids if tag_of.get(o, frozenset()) & want})
            }
        if ring.tags is not None:
            groups = {
                key: kept
                for key, ids in groups.items()
                if (kept := {o for o in ids if ring.tags <= tag_of.get(o, frozenset())})
            }
    if not groups:
        if expand is not None:
            raise ValueError(
                f"eye: no second-hop group {expand!r}; the second hop is empty"
            )
        return ""
    floor = "≥" if len(rows) >= _SECOND_HOP_ROW_CAP else ""
    if expand is not None:
        return _expand_second_hop(
            store, groups, expand, ring=ring, body_handles=body_handles, states=states
        )
    ranked = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    lines = [
        f"— second hop ({len(hop1_ids)} neighbours out; counts — "
        f"expand one with {expand_how}) —"
    ]
    for (kind, label), ids in ranked[:_SECOND_HOP_LINE_CAP]:
        lines.append(f"  {floor}{len(ids)} {kind} via {label}")
    if len(ranked) > _SECOND_HOP_LINE_CAP:
        rest = sum(len(ids) for _key, ids in ranked[_SECOND_HOP_LINE_CAP:])
        lines.append(
            f"    … +{len(ranked) - _SECOND_HOP_LINE_CAP} more groups ({rest} refs)"
        )
    return "\n".join(lines)


def _expand_second_hop(
    store: Store,
    groups: dict[tuple[str, str], set[int]],
    expand: str,
    *,
    ring: RingFilter | None = None,
    body_handles: list[str] | None = None,
    states: dict[str, str] | None = None,
) -> str:
    kind, _, label = expand.partition(":")
    ids = groups.get((kind.strip(), label.strip()))
    if not ids:
        known = ", ".join(f"{k}:{lab}" for k, lab in sorted(groups))
        raise ValueError(f"eye: no second-hop group {expand!r}; groups here: {known}")
    shown = sorted(ids)[:_SECOND_HOP_EXPAND_CAP]
    refs = store.fetch_refs_by_ids(shown)
    chips = _row_chips(store, refs, ring=ring)
    # In an expanded second hop these are the only neighbour rows printed.
    # Resolve them together with the focal body's handles and return the same
    # snapshot to _rings for its body courtesy lines.
    if states is None:
        states = {}
    states.update(
        safe_entity_states(
            store,
            [*(body_handles or []), *_entity_handles_for_refs(refs).values()],
        )
    )
    _entity_row_chips(store, refs, chips, states)
    lines = [f"— second hop: {len(ids)} {kind} via {label} —"]
    lines.extend(
        f"  {_neighbor_label(refs[i], i, chips=chips.get(i, ''))}"
        for i in shown
        if i in refs
    )
    if len(ids) > len(shown):
        lines.append(f"    … +{len(ids) - len(shown)} more")
    return "\n".join(lines)


#: Nearest neighbours the ``+recall`` rung lists (``fisheye-everywhere.md``
#: open question: start k=8, same kind + finding).
_RECALL_K = 8
#: Cosine-distance floor for ``+recall``: past it a "neighbour" is just the
#: closest unrelated chunk, and listing it would read as a connection.
#: Public name — the machine-edge write gate
#: (:mod:`precis.store._links_ops`) anchors its "RAG would co-retrieve the
#: pair" check to this same floor, and so does the gardener relink/prune
#: band (``graph.garden.candidates.RELINK_MIN_DISTANCE``).
RECALL_MAX_DISTANCE = 0.6


def _linked_ref_ids(store: Store, ref_id: int) -> set[int]:
    """Every ref a live edge joins to ``ref_id`` — either direction, any
    relation (gr555999). ``+recall`` skips them: they are already
    structural neighbours the link rungs render, so a semantic hit on one
    would restate the edge instead of surfacing an unlinked near-match."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT src_ref_id, dst_ref_id FROM links "
            "WHERE src_ref_id = %s OR dst_ref_id = %s",
            (ref_id, ref_id),
        ).fetchall()
    linked = {int(r) for row in rows for r in row}
    linked.discard(ref_id)
    return linked


def _recall_promote(ref_id: int, kind: str, hits: list[Any]) -> str:
    """The ``+recall`` rung's promote affordance (gr555999): the rung lists
    only unlinked neighbours, so every hit carries one ready-to-run
    ``link(...)`` — ``rel='related-to'`` by default; a sharper rel
    (``derived-from``, ``entails``, ``qualifies``, …) is better when one
    applies. The agent decides and calls ``link`` itself — nothing here
    writes an edge."""
    from precis.utils.next_block import render_next_section

    focus = handle_registry.try_format(kind, ref_id) or str(ref_id)
    calls: list[tuple[str, str]] = []
    for ref in hits:
        rid = int(ref.id)
        hkind = str(getattr(ref, "kind", "") or kind)
        handle = handle_registry.try_format(hkind, rid)
        ident = handle or str(getattr(ref, "slug", None) or rid)
        calls.append(
            (
                f"{render_verb('link', kind, id=str(focus), target=f'{hkind}:{ident}', rel='related-to')}",
                f"promote {handle or ident} to a real edge",
            )
        )
    calls.append(
        (
            'get {"path": "skill/get", "id": "precis-relations"}',
            "a sharper rel than 'related-to' when one applies "
            "(derived-from, entails, qualifies, …)",
        )
    )
    return render_next_section(calls)


def _recall(
    store: Store,
    ref_id: int,
    kind: str,
    *,
    ring: RingFilter | None,
    label: str = "",
) -> str:
    """The ``+recall`` rung: the k nearest chunks by embedding, same kind +
    ``finding``, each with its gist line. Similarity, not edges — the ring
    above says what is linked; this says what is *about* the same thing and
    was never linked (``refeye``'s module docstring draws the same line),
    so refs already linked to the focus are excluded in the query and each
    hit carries a promote-to-``link`` call (:func:`_recall_promote`,
    gr555999). ``label`` (``" · fi12"``) names the focus in the heading —
    a batch eye renders one recall section per requested ref.
    A ring filter narrows this rung too: kinds intersect the same-kind +
    ``finding`` leg, ``spaces`` override the focus's own partition, and
    ``tags`` AND onto the tag clause — ``scratch-for:td<N>`` scopes the
    hits to one task's scratch.
    """
    seed = store.chunks.seed_chunk_for_ref(ref_id)
    vec = store.chunks.get_chunk_vector(seed) if seed is not None else None
    if vec is None:
        return f"— recall{label}: no embedded chunk on this ref yet —"
    kinds = sorted({kind, "finding"})
    if ring is not None and ring.kinds is not None:
        kinds = sorted(set(kinds) & ring.kinds)
    # A SPACE: tag is a partition (research / repo-dev / personal): recall
    # stays inside the focus's own, filtered in the query so k fills from it —
    # or inside the space a ring filter selected instead.
    if ring is not None and ring.spaces is not None:
        space = sorted(f"SPACE:{s}" for s in ring.spaces)
    else:
        space = [str(t) for t in store.tags_for(ref_id) if t.prefix == "SPACE"]
    if not kinds:
        return (
            f"— recall{label} (nearest by embedding) —\n"
            "  — the filter excludes this leg —"
        )
    want_tags = [
        *space,
        *(sorted(ring.tags) if ring is not None and ring.tags is not None else []),
    ]
    hits = store.chunks.search_chunks_semantic(
        query_vec=vec,
        kinds=kinds,
        tags=want_tags or None,
        limit=_RECALL_K * 3,
        max_distance=RECALL_MAX_DISTANCE,
        # Refs the focus already links to or from (any rel) are structural
        # neighbours the ring rungs show — exclude them in the query so the
        # cap refills from the next-ranked unlinked candidates (gr555999).
        exclude_ref_ids=[ref_id, *_linked_ref_ids(store, ref_id)],
        # memory-like kinds embed their whole-ref card (ord -1), not a body
        # chunk; let it match, as `seed_chunk_for_ref` does for the seed.
        card_kinds=("card_combined",),
    )
    chips = _row_chips(
        store,
        {int(ref.id): ref for _b, ref, _d in hits},
        ring=ring,
    )
    seen: set[int] = set()
    kept: list[Any] = []
    lines = [
        f"— recall{label} (nearest by embedding, {'+'.join(kinds)}, k≤{_RECALL_K}) —"
    ]
    for block, ref, dist in hits:
        rid = int(ref.id)
        if rid in seen:
            continue  # one line per ref: its nearest chunk speaks for it
        if _scope_masks(ref):
            # A masked hit prints neither label nor gist — an
            # out-of-scope conv's chunk excerpt would carry the
            # conversation's text.
            continue
        seen.add(rid)
        kept.append(ref)
        cached = (
            store.get_cache_entry_by_ref_id(kind=kind, ref_id=rid)
            if kind in _CACHE_EYE_KINDS and ref.kind == kind
            else None
        )
        withhold, notice = cache_body_notice(cached[1].meta if cached else None)
        gist = (
            ""
            if withhold
            else _cap(" ".join((block.text or "").split()), _CHUNK_SUMMARY_CAP)
        )
        lines.append(
            f"  {_neighbor_label(ref, rid, chips=chips.get(rid, ''))}  ({1 - dist:.2f})"
        )
        if notice:
            lines.append(f"    {notice.splitlines()[0]}")
        if gist:
            lines.append(f"    {gist}")
        if len(seen) == _RECALL_K:
            break
    if not seen:
        lines.append("  — nothing within the similarity floor —")
        return "\n".join(lines)
    return "\n".join(lines) + _recall_promote(ref_id, kind, kept)


#: The ``— tree —`` ring of a todo with no parent, peers or children.
TODO_LONE_LEAF = "— tree —\nlone leaf — no parent, peers or children"


def _rings(
    store: Store,
    ref_id: int,
    kind: str,
    ext: Extent,
    *,
    recall: bool,
    expand: str | None,
    ring: RingFilter | None,
    body: str = "",
    handle: str | None = None,
    inline_chunks: set[int | None] | None = None,
) -> list[str]:
    """Every neighbourhood section a non-tree eye appends at ``ext``:
    the first hop at ``fisheye+1hop`` and up, the second hop at
    ``fisheye+2hop``, recall when asked. ``ring`` narrows all three.
    An empty requested hop names the explicit recall call; never run the
    extra search without the caller's ``+recall`` opt-in. Todo trees use
    ``refs.parent_id`` rather than links, but still fill the first hop —
    and the ``— tree —`` ring renders even when empty, as an explicit
    lone-leaf line (gr568413). ``inline_chunks`` contains only attachments
    whose links were rendered inline; omit those edges from the first hop.
    """
    sections: list[str] = []
    tree = ""
    if kind == "todo" and ext >= Extent.HOP1:
        from precis.todo.work_view import render_tree_ring

        tree = render_tree_ring(store, ref_id)
    hop1, refs = (
        _first_hop(
            store,
            ref_id,
            ring=ring,
            edges=[
                e
                for e in _neighbourhood_edges(store, ref_id)
                if (e[3] if e[0] == ref_id else e[4]) not in inline_chunks
            ]
            if inline_chunks
            else None,
        )
        if ext >= Extent.HOP1
        else ({}, {})
    )
    handles = entity_handles(body)
    neighbour_handles = _entity_handles_for_refs(refs).values()
    # Expansion renders only second-hop rows, discovered by _second_hop.
    # Defer this one batch until those ids are available.
    defer_states = (
        ext >= Extent.HOP2 and bool(hop1) and expand is not None and ":" in expand
    )
    states = (
        {}
        if defer_states
        else safe_entity_states(store, [*handles, *neighbour_handles])
    )
    if ext >= Extent.HOP1:
        first_hop_label = expand if expand is not None and ":" not in expand else None
        if first_hop_label is not None:
            sections.append(
                _expand_first_hop(
                    store, ref_id, hop1, refs, first_hop_label, ring=ring, states=states
                )
            )
        elif expand is None:
            sections.append(
                _render_ring(store, ref_id, hop1, refs, ring=ring, states=states)
            )
        if ext >= Extent.HOP2 and first_hop_label is None:
            sections.append(
                _second_hop(
                    store,
                    ref_id,
                    # ``hop1`` above excludes the edges whose links rendered
                    # inline; the second hop must still expand from every
                    # first-hop neighbour, including those, so the full
                    # hop is fetched again here — intentional (gr703057).
                    _first_hop(store, ref_id, ring=ring)[0] if inline_chunks else hop1,
                    expand=expand,
                    ring=ring,
                    body_handles=handles,
                    states=states,
                )
            )
        if (
            expand is None
            and not sections[-1]
            # Inline links are not missing first-hop neighbours — they
            # already sit under their chunk in the focus block, so an
            # empty remaining 1-hop ring stays silent (gr703057). At
            # ``fisheye+2hop`` the line names the *second* hop, which
            # inline placement says nothing about — keep it.
            and (ext >= Extent.HOP2 or (not inline_chunks and not tree))
        ):
            hops = 2 if ext >= Extent.HOP2 else 1
            message = (
                f"no structural neighbours at {hops} hop{'s' if hops == 2 else ''}"
            )
            from precis.bench import switches as bench_switches

            # With the recall layer switched off the "wider" call would
            # advertise a rung the server will not run.
            if not recall and bench_switches.current().recall:
                focus = handle or handle_registry.format_handle(kind, ref_id)
                filters: dict[str, list[str]] = {}
                if ring is not None:
                    if ring.kinds is not None:
                        filters["kinds"] = sorted(ring.kinds)
                    if ring.spaces is not None:
                        filters["space"] = sorted(ring.spaces)
                    if ring.tags is not None:
                        filters["tags"] = sorted(ring.tags)
                args = {"ring": filters} if filters else {}
                message += (
                    "; wider: "
                    f"{render_verb('get', kind, id=focus, extent=f'fisheye+{hops}hop+recall', args=args)}"
                )
            sections[-1] = message
    courtesy = courtesy_lines(handles, states, cap=_NEIGHBOR_GROUP_CAP)
    if courtesy:
        sections.insert(0, courtesy)
    if recall:
        sections.append(_recall(store, ref_id, kind, ring=ring))
    if kind == "todo" and ext >= Extent.HOP1:
        # The ``— tree —`` ring is promised on every todo eye at ≥1hop
        # (gr568413): a lone leaf gets an explicit empty-ring line, so a
        # missing ring can't be mistaken for an unimplemented one.
        sections.append(tree or TODO_LONE_LEAF)
    return [s for s in sections if s]
