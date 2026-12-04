"""cite-gap — the classifier→draft citation-gap audit (gr690331).

Reto's ruling (voice 2026-11-19, on backlog idea
classifier-cite-gap-analysis): build on the CURRENT flat classifier —
hierarchy is revisited only if this proves too coarse. The capability:

* **covers** — a draft (and optionally each section heading) declares the
  classifier categories it covers in ``meta.covers``, a list of
  ``topic:<slug>`` slugs from ``data/topics/*.yaml``. When no declaration
  exists, coverage is **derived**: the draft's own ``topic:<slug>`` tags
  plus the categories carried by at least 20% (and at least 2) of the
  papers it already cites — the same rule applied per-section, over the
  papers the section's subtree cites.
* **the gap** — live ``paper``/``patent`` refs tagged ``topic:<covered>``
  that the draft does **not** cite. "Cites" means a ``[pa<N>]``/``[pt<N>]``
  whole-ref token or a ``[pc<N>]``/``[pk<N>]`` chunk token anywhere in a
  live draft chunk, or a finding hub citation resolved as in export.
  Pin suffixes count too. A ``--off-topic-for→`` (or any other disposition) edge on the
  draft is a considered-and-rejected verdict and also closes the gap row
  (see the ``cite_gap_dismiss`` door on ``put(kind='draft')``).
* **rank** — ``confidence × recency × corpus support``:

  * *confidence* is ``refs.meta['classify_topics'][slug]``, the score the
    classifier returned for its strongest matched category (written by
    :mod:`precis.workers.classify_topics`); pre-confidence tags score 1.0.
  * *recency* decays with a 730-day half-life from ``refs.year`` (mid-year)
    or ``created_at``, floored at 0.05 so support/confidence keep mattering
    for older papers.
  * *support* is the corpus count of live candidate-kind refs carrying the
    paper's strongest matched category — a gap in a well-covered topic
    outranks a niche hit.
  * per (paper, category) the product ``confidence·support`` is taken over
    the paper's best matched category, then multiplied by its recency.

* **suggest** — the section whose ``covers`` ∩ the paper's matched
  categories is largest (ties: deeper heading, then reading order). Every
  heading except the first depth-0 title root is a target — a draft's
  sections sit as depth-0 siblings of the title OR nested under it.
* **the pass** — :mod:`precis.workers.cite_gap` restamps
  ``refs.meta['cite_gap']`` per draft after classification runs and writes
  a one-line ``note`` there when new candidates appear; the outline
  surfaces the note on the draft's next open. No events, no push.

Pure local SQL — the classifier spent the LLM already; nothing here does.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from precis.errors import BadInput
from precis.mcpd.verbcall import render_verb
from precis.store._integration_ops import DISPOSITION_RELATIONS
from precis.store._secret_scope import secret_fence, secret_fence_for
from precis.taproot.cite import apply_pin, finding_cite_keys
from precis.utils import handle_registry
from precis.utils.mentions import BARE_BRACKET_REF_PATTERN, parse_pin_suffix

if TYPE_CHECKING:
    from precis.store._draft_ops import DraftChunk
    from precis.store.store import Store
    from precis.store.types import Ref, Relation

#: Ref kinds the gap audits — the same set ``classify_topics`` tags.
CANDIDATE_KINDS: tuple[str, ...] = ("paper", "patent")

#: refs.meta key a draft uses to declare its classifier coverage (a list of
#: ``topic:<slug>`` slugs — bare slugs, the ``topic:`` prefix is implied).
META_COVERS_KEY = "covers"
#: refs.meta key the cite_gap pass maintains on each draft.
META_CITE_GAP_KEY = "cite_gap"
#: refs.meta key classify_topics stamps with ``{slug: confidence}``.
META_CONFIDENCE_KEY = "classify_topics"
#: chunk meta key a section heading uses to narrow the draft's coverage.
CHUNK_COVERS_KEY = "covers"

#: A category is draft-covered when at least this fraction of the papers it
#: cites carries ``topic:<c>`` — AND at least _DERIVED_MIN_PAPERS papers do
#: (a 1-of-1 cite must not mint coverage by itself).
DERIVED_COVERS_MIN_FRACTION = 0.2
_DERIVED_MIN_PAPERS = 2

RECENCY_HALF_LIFE_DAYS = 730.0
RECENCY_FLOOR = 0.05
#: Pre-confidence ``topic:<slug>`` tags (or a model reply missing the key)
#: count as a certain classification — the tag's presence is the evidence.
LEGACY_CONFIDENCE = 1.0

DISMISS_RELATION: Relation = "off-topic-for"


# ── derived covers ────────────────────────────────────────────────────


def coerce_covers(raw: Any) -> list[str] | None:
    """Validate a ``covers`` declaration (ref-meta or chunk-meta write).

    ``None`` or ``[]`` returns ``None`` — the caller's "clear" signal (the
    key is removed and coverage derives from cited papers again). Every
    entry must be a taxonomy slug (``data/topics/*.yaml``, bare form —
    ``"noxrr"``, not ``"topic:noxrr"``); anything else is a ``BadInput``
    naming the valid slugs."""
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)):
        raise BadInput(
            f"covers must be a list of classifier category slugs; got {raw!r}",
            next="covers=['noxrr', 'nh3-synthesis']; [] or null clears "
            "(coverage derives from cited papers)",
        )
    if not raw:
        return None
    if any(not isinstance(s, str) or not s.strip() for s in raw):
        raise BadInput(
            "covers entries must be non-empty classifier category slug "
            "strings (or []/null to clear)",
            next="covers=['noxrr', 'nh3-synthesis']; [] or null clears "
            "(coverage derives from cited papers)",
        )
    slugs = sorted({s.strip().lower() for s in raw})
    if any(s.startswith("topic:") for s in slugs):
        raise BadInput(
            "covers entries are bare slugs — 'noxrr', not 'topic:noxrr'",
            next="covers=['noxrr', 'nh3-synthesis']; [] or null clears",
        )
    from precis.workers.classify_topics import all_topic_slugs

    known = set(all_topic_slugs())
    bad = [s for s in slugs if s not in known]
    if bad:
        raise BadInput(
            f"unknown classifier categories {bad}",
            next=f"the taxonomy is {sorted(known)} (data/topics/*.yaml); "
            "add a topic file there first if the category is missing",
        )
    return slugs


def _derived_slugs(
    cited_ids: set[int],
    cited_topics: dict[int, set[str]],
    seed: set[str] | None = None,
) -> tuple[str, ...]:
    """Categories carried by ≥20% (and ≥2) of ``cited_ids``, plus ``seed``
    (the ref's own ``topic:`` tags at draft scope)."""
    n = len(cited_ids)
    counts: Counter[str] = Counter()
    for rid in cited_ids:
        counts.update(cited_topics.get(rid, ()))
    out = set(seed or ())
    for slug, k in counts.items():
        if n and k >= _DERIVED_MIN_PAPERS and k / n >= DERIVED_COVERS_MIN_FRACTION:
            out.add(slug)
    return tuple(sorted(out))


# ── citation mining ───────────────────────────────────────────────────

_CHUNK_TO_REF_QUERY = "SELECT chunk_id, ref_id FROM chunks WHERE chunk_id = ANY(%s)"


def _finding_sources(
    store: Store, finding_id: int, op: str | None, handles: tuple[str, ...]
) -> set[int]:
    if store.get_ref(kind="finding", id=finding_id) is None:
        return set()
    cite = finding_cite_keys(store, finding_id)
    keys = cite.cite_keys
    if op and cite.evidence is not None:
        keys = apply_pin(
            store,
            derived_cite_keys=keys,
            op=op,
            handles=list(handles),
            evidence=cite.evidence,
            label=f"fi{finding_id}",
        ).cite_keys
    return {
        ref.id
        for key in keys
        for kind in CANDIDATE_KINDS
        if (ref := store.get_ref(kind=kind, id=key)) is not None
    }


def _mine_citations(
    store: Store, chunks: list[DraftChunk]
) -> tuple[dict[int, set[int]], set[int]]:
    """Cited paper/patent ref-ids — per citing chunk, and the whole-draft set.

    Counts ``[pa<N>]``/``[pt<N>]`` whole-ref handles, ``[pc<N>]``/``[pk<N>]``
    chunk handles (resolved chunk→ref), finding sources, and pin suffixes
    (a ``[fi12>pa5]`` pin is a reference to pa5)."""
    refs_by_chunk: dict[int, set[int]] = {}
    chunks_by_chunk: dict[int, set[int]] = {}
    want: set[int] = set()
    findings: dict[tuple[int, str | None, tuple[str, ...]], set[int]] = {}
    for c in chunks:
        for m in BARE_BRACKET_REF_PATTERN.finditer(c.text or ""):
            bare = m.group("bare")
            op, handles = parse_pin_suffix(m.group("pin"))
            if bare and bare[0] not in "¶§":
                p = handle_registry.parse(bare)
                if p is not None and p[0] == "finding" and not p[1]:
                    key = (p[2], op, tuple(handles))
                    if key not in findings:
                        findings[key] = _finding_sources(store, *key)
                    refs_by_chunk.setdefault(c.chunk_id, set()).update(findings[key])
                    if findings[key]:
                        continue
                if p is not None and p[0] in CANDIDATE_KINDS:
                    (chunks_by_chunk if p[1] else refs_by_chunk).setdefault(
                        c.chunk_id, set()
                    ).add(p[2])
                    if p[1]:
                        want.add(p[2])
            for h in handles:
                p = handle_registry.parse(h)
                if p is not None and p[0] in CANDIDATE_KINDS:
                    (chunks_by_chunk if p[1] else refs_by_chunk).setdefault(
                        c.chunk_id, set()
                    ).add(p[2])
                    if p[1]:
                        want.add(p[2])
    chunk_to_ref: dict[int, int] = {}
    if want:
        with store.pool.connection() as conn:
            rows = conn.execute(_CHUNK_TO_REF_QUERY, (sorted(want),)).fetchall()
        chunk_to_ref = {int(r[0]): int(r[1]) for r in rows}
    per_chunk: dict[int, set[int]] = {
        cid: set(ids) for cid, ids in refs_by_chunk.items()
    }
    for cid, pks in chunks_by_chunk.items():
        per_chunk.setdefault(cid, set()).update(
            rid for pk in pks if (rid := chunk_to_ref.get(pk)) is not None
        )
    cited: set[int] = set()
    for ids in per_chunk.values():
        cited |= ids
    visible = {
        rid
        for rid, ref in store.fetch_refs_by_ids(cited, include_deleted=False).items()
        if ref.kind in CANDIDATE_KINDS
    }
    for ids in per_chunk.values():
        ids.intersection_update(visible)
    return per_chunk, visible


def _topic_map(store: Store, ref_ids: set[int]) -> dict[int, set[str]]:
    """``{ref_id: {topic slug, …}}`` for the given refs' ``topic:<slug>`` tags."""
    if not ref_ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT rt.ref_id, t.value FROM ref_tags rt "
            "JOIN tags t ON t.tag_id = rt.tag_id "
            "WHERE t.namespace = 'OPEN' AND t.value LIKE 'topic:%%' "
            "AND rt.ref_id = ANY(%s) "
            f"AND {secret_fence_for('rt.ref_id', path='cite-gap topics')}",
            (sorted(ref_ids),),
        ).fetchall()
    out: dict[int, set[str]] = {}
    for rid, value in rows:
        out.setdefault(int(rid), set()).add(str(value).split(":", 1)[1])
    return out


# ── sections ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SectionCover:
    """One suggestion target: a section heading with its covers."""

    chunk_id: int
    dc: str
    title: str
    depth: int
    covers: tuple[str, ...]
    covers_source: str  # 'meta' | 'derived' | 'none'


def _sections(
    chunks: list[DraftChunk],
    per_chunk: dict[int, set[int]],
    cited_topics: dict[int, set[str]],
) -> list[SectionCover]:
    out: list[SectionCover] = []
    # Every heading except the first depth-0 one — the document's title
    # root. Sections sit either as depth-0 siblings of the title (the
    # ``at={'after': <title>}`` layout) or nested under it; both count.
    title_seen = False
    for i, c in enumerate(chunks):
        if c.chunk_kind != "heading":
            continue
        if not title_seen and c.depth == 0:
            title_seen = True
            continue
        title_seen = True
        explicit = c.meta.get(CHUNK_COVERS_KEY)
        if explicit is not None:
            cov = tuple(
                sorted({str(s).strip().lower() for s in explicit if isinstance(s, str)})
            )
            src = "meta" if cov else "none"
        else:
            sub = set(per_chunk.get(c.chunk_id, ()))
            for s in chunks[i + 1 :]:
                if s.depth <= c.depth:
                    break
                sub |= per_chunk.get(s.chunk_id, set())
            cov = _derived_slugs(sub, cited_topics)
            src = "derived" if cov else "none"
        out.append(
            SectionCover(
                chunk_id=c.chunk_id,
                dc=c.dc,
                title=(c.text or "").splitlines()[0] if c.text else "",
                depth=c.depth,
                covers=cov,
                covers_source=src,
            )
        )
    return out


def _suggest_section(
    matched: tuple[str, ...], sections: list[SectionCover]
) -> SectionCover | None:
    m = set(matched)
    best: SectionCover | None = None
    best_n = 0
    for s in sections:
        n = len(m & set(s.covers))
        if n > best_n or (
            n == best_n and n > 0 and best is not None and s.depth > best.depth
        ):
            best, best_n = s, n
    return best


# ── ranking ───────────────────────────────────────────────────────────


def _recency(year: int | None, created_at: datetime | None, now: datetime) -> float:
    base: datetime | None = None
    if year:
        try:
            base = datetime(int(year), 7, 1, tzinfo=UTC)
        except (TypeError, ValueError):
            base = None
    if base is None and created_at is not None:
        base = created_at if created_at.tzinfo else created_at.replace(tzinfo=UTC)
    if base is None:
        return 1.0
    age_days = max(0.0, (now - base).total_seconds() / 86400.0)
    return max(RECENCY_FLOOR, 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS))


def _confidence(meta: dict[str, Any] | None, slug: str) -> float:
    d = (meta or {}).get(META_CONFIDENCE_KEY)
    if isinstance(d, dict):
        v = d.get(slug)
        if v is not None:
            try:
                return min(1.0, max(0.0, float(v)))
            except (TypeError, ValueError):
                pass
    return LEGACY_CONFIDENCE


def _support_counts(store: Store, covers: tuple[str, ...]) -> dict[str, int]:
    """Live candidate-kind ref count per covered ``topic:<c>``."""
    if not covers:
        return {}
    vals = [f"topic:{c}" for c in covers]
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT t.value, count(DISTINCT rt.ref_id) FROM ref_tags rt "
            "JOIN tags t ON t.tag_id = rt.tag_id AND t.namespace = 'OPEN' "
            "JOIN refs r ON r.ref_id = rt.ref_id AND r.retired_at IS NULL "
            "AND r.kind = ANY(%s) "
            "WHERE t.value = ANY(%s) "
            f"AND {secret_fence(path='cite-gap support')} GROUP BY t.value",
            (list(CANDIDATE_KINDS), vals),
        ).fetchall()
    return {str(v).split(":", 1)[1]: int(n) for v, n in rows}


# ── the report ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class CiteGapRow:
    ref_id: int
    handle: str  # pa<N> / pt<N>
    kind: str
    title: str
    year: int | None
    matched: tuple[str, ...]  # covered categories this candidate carries
    confidence: float
    support: int
    recency: float
    score: float
    suggest_dc: str | None
    suggest_title: str | None


@dataclass(frozen=True)
class CiteGapReport:
    covers: tuple[str, ...]
    covers_source: str  # 'meta' | 'derived' | 'none'
    cited_count: int
    dismissed_count: int
    sections: tuple[SectionCover, ...]
    rows: tuple[CiteGapRow, ...]

    @property
    def pending_ids(self) -> list[int]:
        return sorted(r.ref_id for r in self.rows)


def compute_cite_gap(
    store: Store, ref: Ref, *, now: datetime | None = None
) -> CiteGapReport:
    """The full cite-gap audit for one draft ref — pure reads."""
    now = now or datetime.now(UTC)
    chunks = store.drafts.reading_order(ref.id)
    per_chunk, cited_ids = _mine_citations(store, chunks)
    cited_topics = _topic_map(store, cited_ids)

    own = {
        str(t).split(":", 1)[1]
        for t in store.tags_for(ref.id)
        if str(t).startswith("topic:")
    }
    explicit = (ref.meta or {}).get(META_COVERS_KEY)
    if explicit is not None:
        covers = tuple(
            sorted({str(s).strip().lower() for s in explicit if isinstance(s, str)})
        )
        covers_source = "meta" if covers else "none"
    else:
        covers = _derived_slugs(cited_ids, cited_topics, seed=own)
        covers_source = "derived" if covers else "none"

    sections = _sections(chunks, per_chunk, cited_topics)
    if not covers:
        return CiteGapReport(
            covers=(),
            covers_source=covers_source,
            cited_count=len(cited_ids),
            dismissed_count=0,
            sections=tuple(sections),
            rows=(),
        )

    vals = [f"topic:{c}" for c in covers]
    fence = secret_fence(path="cite-gap candidates")
    with store.pool.connection() as conn:
        cand_rows = conn.execute(
            "SELECT r.ref_id, r.kind, r.title, r.year, r.created_at, r.meta, "
            "       array_agg(DISTINCT t.value) AS matched "
            "FROM refs r "
            "JOIN ref_tags rt ON rt.ref_id = r.ref_id "
            "JOIN tags t ON t.tag_id = rt.tag_id AND t.namespace = 'OPEN' "
            "WHERE r.retired_at IS NULL AND r.kind = ANY(%s) "
            f"  AND t.value = ANY(%s) AND {fence} "
            "  AND NOT EXISTS ("
            "    SELECT 1 FROM links l WHERE l.src_ref_id = r.ref_id "
            "      AND l.dst_ref_id = %s AND l.relation = ANY(%s)) "
            "GROUP BY r.ref_id, r.kind, r.title, r.year, r.created_at, r.meta",
            (
                list(CANDIDATE_KINDS),
                vals,
                ref.id,
                list(DISPOSITION_RELATIONS),
            ),
        ).fetchall()
        dismissed = (
            conn.execute(
                "SELECT count(DISTINCT l.src_ref_id) FROM links l "
                "JOIN refs r ON r.ref_id = l.src_ref_id AND r.retired_at IS NULL "
                "JOIN ref_tags rt ON rt.ref_id = r.ref_id "
                "JOIN tags t ON t.tag_id = rt.tag_id AND t.namespace = 'OPEN' "
                f"WHERE r.kind = ANY(%s) AND t.value = ANY(%s) AND {fence} "
                "  AND l.dst_ref_id = %s AND l.relation = ANY(%s)",
                (
                    list(CANDIDATE_KINDS),
                    vals,
                    ref.id,
                    list(DISPOSITION_RELATIONS),
                ),
            ).fetchone()
            or (0,)
        )[0]

    support = _support_counts(store, covers)
    rows: list[CiteGapRow] = []
    for rid, kind, title, year, created_at, meta, matched_vals in cand_rows:
        rid = int(rid)
        if rid in cited_ids:
            continue
        matched = tuple(
            sorted(
                {
                    str(v).split(":", 1)[1]
                    for v in (matched_vals or [])
                    if str(v).split(":", 1)[1] in covers
                }
            )
        )
        if not matched:
            continue
        rec = _recency(year, created_at, now)
        best = max(matched, key=lambda c: _confidence(meta, c) * support.get(c, 0))
        conf = _confidence(meta, best)
        sup = support.get(best, 0)
        sec = _suggest_section(matched, sections)
        rows.append(
            CiteGapRow(
                ref_id=rid,
                handle=handle_registry.format_handle(kind, rid),
                kind=kind,
                title=(title or "").partition("\n")[0],
                year=year,
                matched=matched,
                confidence=conf,
                support=sup,
                recency=rec,
                score=rec * conf * sup,
                suggest_dc=sec.dc if sec else None,
                suggest_title=sec.title if sec else None,
            )
        )
    rows.sort(key=lambda r: (-r.score, r.ref_id))
    return CiteGapReport(
        covers=covers,
        covers_source=covers_source,
        cited_count=len(cited_ids),
        dismissed_count=int(dismissed or 0),
        sections=tuple(sections),
        rows=tuple(rows),
    )


#: One line the pass leaves on the draft (refs.meta['cite_gap']['note']);
#: the outline surfaces it on the next open.
def note_line(slug: str, new_rows: list[CiteGapRow], pending: int) -> str:
    handles = ", ".join(r.handle for r in new_rows[:3])
    more = f" (+{len(new_rows) - 3} more)" if len(new_rows) > 3 else ""
    n = len(new_rows)
    return (
        f"cite-gap: {n} new relevant {('paper' if n == 1 else 'papers')} "
        f"({handles}{more}) — {pending} pending; "
        f"{render_verb('get', 'draft', id=str(slug), view='cite-gap')}"
    )


__all__ = [
    "CANDIDATE_KINDS",
    "CHUNK_COVERS_KEY",
    "DERIVED_COVERS_MIN_FRACTION",
    "DISMISS_RELATION",
    "LEGACY_CONFIDENCE",
    "META_CITE_GAP_KEY",
    "META_CONFIDENCE_KEY",
    "META_COVERS_KEY",
    "CiteGapReport",
    "CiteGapRow",
    "SectionCover",
    "coerce_covers",
    "compute_cite_gap",
    "note_line",
]
