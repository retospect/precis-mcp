"""Skill sections, wikilink navigation and shared memory display limits."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from precis.errors import BadInput
from precis.mcpd.verbcall import render_verb
from precis.store.types import _CLOSED_VOCAB, Tag
from precis.utils import handle_registry
from precis.workers.working_set import Extent

if TYPE_CHECKING:
    from precis.store.store import Store

_SUMMARY_CAP = 300
log = logging.getLogger(__name__)

_VERBATIM_CAP = 4000
_NEIGHBOR_TITLE_CAP = 80
_NEIGHBOR_GROUP_CAP = 8
_CHUNK_SUMMARY_CAP = 140
_SKILL_HANDLE_PREFIX = handle_registry.code_for_kind("skill") + ":"
SPACE_AXIS: frozenset[str] = _CLOSED_VOCAB["SPACE"]


@dataclass(frozen=True)
class RingFilter:
    """Select linked skills by kind. Skill files carry no space or record tags."""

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
    handle: str,
    extent: Extent | str | int,
    *,
    q: str | None = None,
    ring: RingFilter | dict[str, Any] | None = None,
    corpus: dict[str, str] | None = None,
) -> str:
    """Render a skill or a numbered section and its requested neighbours."""
    ext, _ = parse_extent(extent)
    filt = RingFilter.parse(ring)
    if q is not None and (ext < Extent.HOP1 or (ext < Extent.HOP2 and ":" in q)):
        raise ValueError(
            "eye: q='<label>' lists one first-hop group at fisheye+1hop; "
            "q='<kind>:<label>' expands a second-hop group at fisheye+2hop"
        )
    if handle.startswith(_SKILL_HANDLE_PREFIX):
        return _render_skill_eye(handle, ext, expand=q, ring=filt, corpus=corpus)
    raise ValueError(f"expected a skill handle, got {handle!r}")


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


_HUB_TAG = "section:index"
RECALL_MAX_DISTANCE = 0.6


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
