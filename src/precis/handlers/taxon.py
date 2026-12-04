"""TaxonHandler — nodes in the term taxonomy (migrations 0173 kind, 0174 seed).

The ``concept`` numeric-ref pattern: ``refs.title`` = the print label, text is
``"<name> — <definition>"``, the definition lands in ``meta.definition``, and
the only chunk is the reused ``card_combined`` at ord -1 (name + definition +
aliases) so a node is a vector in the corpus manifold. There is no ord 0 body.

Node keys arrive through the verb-level ``put(meta=...)`` and are checked
against the fixed key set in :mod:`precis.taxonomy.nodes`. ``status`` is
earned, not put: a new node is ``proposed`` and a caller asking for anything
else is refused.

Stage B adds the hierarchy: ``link(rel='specialises', target='taxon:N',
meta={'axis': ...})`` (child -> parent), ``get(view='path')`` and
``get(id='/unrooted')``. Stage D (the seed, migration 0174) adds
``get(id='/unmapped')``: seeded nodes whose legacy dimension label had no
mapping and so carry no ``dimension_kind``. The link rules (taxon at both ends, no cycle, the
inherited start-node contract) live in
:func:`precis.utils.link_tag_ops.guard_taxon_hierarchy`, called from every
link door; traversal is :mod:`precis.store._taxon_ops`.

Stage C adds search and dedup:

* ``search(q=...)`` is lexical on name AND definition (the ``card_combined``
  chunk is scanned via ``search_card_kinds``) fused with the embedding leg,
  and works with the embedder down.
* ``search(under=<node>, axis=, depth=)`` returns exactly the descendants of
  ``under`` (never ``under`` itself), ``axis=`` restricting every hop to edges
  whose ``meta.axis`` matches, ``depth=N`` meaning <= N hops. With ``q=`` the
  hits are ranked and intersected with that set; without it the set is listed
  by depth then name.
* ``put`` refuses a likely duplicate (name/alias match — a slug alone is
  too lossy to prove identity — then embedding nearest-neighbour under
  ``DEDUP_MAX_DISTANCE`` when an embedder answers, lexical-only when it
  does not). A candidate is **suppressed only on an
  explicit dimension mismatch**: both sides carry ``dimension_kind`` and the
  kinds differ, or both are ``si`` with different ``si_vector``. A side with
  no ``dimension_kind`` stays compatible. ``dedup=False`` mints anyway.
* A node is addressed by numeric id, ``tn<id>`` handle, ``taxon:<id>``, or a
  slash path of names/slugs/aliases (``measurand/temperature``) — resolved on
  ``get``, ``under=`` and ``link(target='taxon:...')``. Each path segment is
  satisfied by any ancestor of the node the next segment matched, not only
  the direct parent (ontology-v2 slice 0c). A path never starts with ``/``
  (that is a list view); an ambiguous or unmatched path is refused with
  candidates.
"""

from __future__ import annotations

import logging
import re
from typing import Any, ClassVar

from precis.errors import BadInput, NotFound, Unsupported
from precis.handlers._numeric_ref import _BASE_VIEWS, NumericRefHandler
from precis.protocol import KindSpec
from precis.reading.concepts import normalize_name, split_name_def
from precis.response import Response
from precis.store import Ref
from precis.taxonomy.nodes import (
    BOUNDARY_KEYS,
    EDITABLE_KEYS,
    STATUS_PROPOSED,
    dimension_clash,
    explicitly_distinguished,
    initial_taxon_meta,
    matches_term,
    mirror_namespace,
    resolves_term,
    slugify,
    taxon_card_text,
    validate_taxon_meta,
)
from precis.utils import handle_registry
from precis.utils.embed_query import query_vec_for
from precis.utils.lexical import lexical_overlap
from precis.utils.link_tag_ops import merge_link_reason
from precis.utils.match_all import fold_match_all_q

log = logging.getLogger(__name__)

_SENTENCE_END = re.compile(r"(?<=[.!?])\s")

#: Cosine-distance cutoff for the embedding leg of put-time dedup (0 =
#: identical). Tight on purpose: a near-miss that is really a different term
#: must mint, and ``dedup=False`` is one kwarg away. The general search floor
#: is 0.65; this is a "same term, reworded" bar.
DEDUP_MAX_DISTANCE = 0.25

#: Nearest-sibling refusal at mint (slice 1 of docs/backlog/taxon-facet-
#: navigation.md): a new node under a parent is compared with that parent's
#: existing children. UNCALIBRATED — both cutoffs are first guesses pending the
#: hand-judged sibling-pair calibration the item lists as an open question
#: (together with ``DEDUP_MAX_DISTANCE``). ``SIBLING_MAX_DISTANCE`` is the
#: cosine distance of the embedding leg. It runs before the embedding leg of
#: dedup (see :meth:`TaxonHandler._mint_checks`), so it must be at least
#: ``DEDUP_MAX_DISTANCE``: a near sibling then gets the sibling refusal
#: (sharpen the definition), not "use the existing node".
#: ``SIBLING_MIN_OVERLAP`` is the content-word Jaccard of the two definitions
#: (names excluded), used only when no embedder answers.
SIBLING_MAX_DISTANCE = DEDUP_MAX_DISTANCE
SIBLING_MIN_OVERLAP = 0.7

#: Dedup candidates named in a refusal (the rest are counted).
_DEDUP_SHOW = 5
_GLOSS_CHARS = 80  # definition prefix on a candidate line

#: Cap on ``get(view='meta', id=[...])`` — matches the numeric-ref batch
#: cap (``_numeric_ref.BATCH_ID_CAP``).
_META_VIEW_CAP = 50


def _dimension_clash(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Alias kept for the call sites below; the rule itself lives in
    :func:`precis.taxonomy.nodes.dimension_clash` so the graph gardener
    (which must not import handlers) applies the same hard gate."""
    return dimension_clash(a, b)


def _lede(definition: str) -> str:
    """First sentence of a definition (the node's stand-alone summary)."""
    d = (definition or "").strip()
    return _SENTENCE_END.split(d, maxsplit=1)[0] if d else ""


#: Semantic-only fallback hits shown when ``q`` matches no taxon by name.
_NEAREST_CAP = 3

#: Unit keys ``edit`` accepts only while no live ``measures`` row pins the
#: node's unit (ontology-v2 slice 0b). Distinct from ``EDITABLE_KEYS`` —
#: these are gated on data, not unconditionally editable.
_UNIT_KEYS: frozenset[str] = frozenset({"canonical_unit", "display_unit"})


class TaxonHandler(NumericRefHandler):
    owns_under = True
    #: ``get(id=[...])`` takes a list of node refs, paths included (gr714645).
    batch_ids: ClassVar[bool] = True

    #: Agent-authored assertions (graph-node-trust-state slice 1).
    trust_origin: ClassVar[str | None] = "generated"
    #: ``edit(id=[...])`` repeats the same edit per id in one transaction
    #: (gr514482); the method itself keeps its scalar-id signature.
    edit_id_list: ClassVar[str] = "repeat"

    spec: ClassVar[KindSpec] = KindSpec(
        kind="taxon",
        title="Taxon",
        description=(
            "A node in the term taxonomy: a named term with an embeddable "
            "definition, an earned status (proposed / systematic), an optional "
            "dimension (dimension_kind + si_vector) and, on start nodes, a "
            "required-key contract. put text='<name> — <definition>' (node keys "
            "in meta=; a likely duplicate is refused unless dedup=False). Nodes "
            'form a DAG via create {"path": "taxon/link", "rel": "specialises", "meta": {"axis": "<axis>"}}; '
            'get {"path": "taxon/get", "view": "path"} shows the chains up to the start nodes; '
            'get {"path": "taxon/get", "view": "children", "id": "<id>"} lists direct children; '
            'search {"t": "taxon", "q": "<q>"} matches name and definition, search {"t": "taxon", "under": "<under>", "axis": "<axis>", '
            '"depth": "<depth>"} lists descendants. Ids: 42, tn42, or a path '
            "'measurand/temperature'. See me693578."
        ),
        supports_get=True,
        supports_search=True,
        supports_search_hits=True,
        supports_put=True,
        supports_edit=True,
        supports_delete=True,
        supports_tag=True,
        supports_link=True,
        is_numeric=True,
        id_required=False,
        note_like=True,
    )

    kind: ClassVar[str] = "taxon"
    sense: ClassVar[str] = "taxon"
    #: ``put`` declares ``title=`` (composed with ``body=`` below), yet a
    #: ``title=`` + ``text=`` pair still reads as the first-line fold —
    #: dispatch resolves it before this method's ambiguity refusal.
    title_is_first_line: ClassVar[bool] = True

    #: Embeddable `card_combined` (name + definition + aliases), as concept.
    emits_card: ClassVar[bool] = True
    accepts_put_meta: ClassVar[bool] = True
    #: A taxon has no body chunk: name + definition live only in the ord -1
    #: card, so the lexical/hybrid search scans it (definition-only words hit).
    search_card_kinds: ClassVar[tuple[str, ...] | None] = ("card_combined",)

    def _initial_meta(self, text: str, tags: list[str]) -> dict[str, Any]:
        name, definition = split_name_def(text)
        return initial_taxon_meta(name, definition)

    def _merge_put_meta(
        self, text: str, meta: dict[str, Any], put_meta: dict[str, Any]
    ) -> dict[str, Any]:
        status = put_meta.get("status")
        if status is not None and status != STATUS_PROPOSED:
            raise BadInput(
                f"status={status!r} cannot be set on put: status is earned, "
                "a new taxon is always 'proposed'",
                next="omit status; promotion to 'systematic' is a usage test, not a put",
            )
        checked = validate_taxon_meta(put_meta, check_si_unit=True)
        out = dict(meta)
        for key, val in checked.items():
            # name/norm_name/slug are derived from the text; the text's
            # definition wins over a meta one.
            if key in ("name", "norm_name", "slug"):
                continue
            if key == "definition" and out.get("definition"):
                continue
            out[key] = val
        # Re-run on the merged node so cross-key rules see the final state.
        return validate_taxon_meta(out, check_si_unit=True)

    def _card_text_for(self, text: str, meta: dict[str, Any]) -> str:
        return taxon_card_text(
            meta.get("name", ""), meta.get("definition", ""), meta.get("aliases")
        )

    def _ref_title(self, text: str) -> str:
        return split_name_def(text)[0] or text

    # ── id resolution: numeric, handle, taxon:<id>, path form ───────

    def _find_resolve_ref(self, id: Any) -> Ref:
        """Taxon path/spec ids resolve like they do on ``get``."""
        return self._resolve_live_ref(self._coerce_id(self._resolve_spec(id)))

    def _resolve_spec(self, spec: str | int) -> int:
        """A node reference to its ref id: ``42``, ``'42'``, ``tn42``,
        ``taxon:42``, or a slash path of names/slugs/aliases
        (``measurand/temperature``; a single segment is a plain term lookup).
        Path/term forms raise on none or several matches."""
        if isinstance(spec, int):
            return spec
        s = str(spec).strip()
        if s.startswith("taxon:"):
            s = s[len("taxon:") :].strip()
        if not s:
            raise BadInput(
                "empty taxon reference", next='get {"path": "taxon/get", "id": 42}'
            )
        if s.isdigit():
            return int(s)
        parsed = handle_registry.parse(s)
        if parsed is not None and parsed[0] == self.kind and not parsed[1]:
            return parsed[2]
        return self._resolve_path(s)

    def resolve_node(self, spec: str | int) -> int:
        """Public form of the node reference grammar (``42``, ``tn42``,
        ``taxon:42``, ``measurand/temperature``) for sibling kinds, which
        resolve a ``property=`` the same way."""
        return self._resolve_spec(spec)

    def node_path(self, ref_id: int) -> str:
        """``top/…/node`` slug path of a node, for display."""
        return self._path_label(ref_id)

    def _term_matches(self, term: str) -> list[int]:
        """Ids ``term`` may *address* — name, alias or slug (the loose
        surface of :meth:`Store.taxon_find_by_term`). Slugs fold symbols
        away, so this is resolution, not identity: callers that need "the
        term IS the node" go through :meth:`_identity_matches`."""
        return self.store.taxon_find_by_term(
            slug=slugify(term), norm=normalize_name(term)
        )

    def _identity_matches(self, term: str) -> list[int]:
        """The subset of :meth:`_term_matches` that ``term`` names exactly
        (:func:`precis.taxonomy.nodes.matches_term`) — the surface for
        dedup and the ``exact:`` lead, so ``DimeNet`` cannot claim
        ``DimeNet++`` over their shared ``dimenet`` slug (gr722401)."""
        ids = []
        for rid in self._term_matches(term):
            ref = self.store.get_ref(kind=self.kind, id=rid)
            if ref is not None and matches_term(ref.meta or {}, term):
                ids.append(rid)
        return ids

    def _slug_of(self, ref_id: int) -> str:
        ref = self.store.get_ref(kind=self.kind, id=ref_id)
        if ref is None:
            return "?"
        return str((ref.meta or {}).get("slug") or slugify(ref.title))

    def _path_label(self, ref_id: int) -> str:
        """``top/…/node`` slug path along each node's first parent."""
        chain = [self._slug_of(ref_id)]
        seen = {ref_id}
        cur = ref_id
        while True:
            parents = self.store.taxon_parents(cur)
            if not parents or parents[0][0] in seen:
                break
            cur = parents[0][0]
            seen.add(cur)
            chain.append(self._slug_of(cur))
        return "/".join(reversed(chain))

    def _candidate_lines(self, ids: list[int]) -> str:
        out = []
        for rid in ids[:_DEDUP_SHOW]:
            handle, name = self._node_label(rid)
            line = f"  {handle} {name} ({self._path_label(rid)})"
            ref = self.store.get_ref(kind=self.kind, id=rid)
            if gloss := ((ref.meta or {}).get("definition") if ref else None):
                line += f" — {gloss[:_GLOSS_CHARS]}"
            out.append(line)
        if len(ids) > _DEDUP_SHOW:
            out.append(f"  … {len(ids) - _DEDUP_SHOW} more")
        return "\n".join(out)

    def _ancestor_matches(self, node: int, segs: list[str]) -> bool:
        """Does some ancestor chain of ``node`` read ``segs`` (nearest
        ancestor last)? Each segment is satisfied by ANY ancestor of the
        node the next segment matched — ``a/b`` resolves ``b`` with ``a`` an
        ancestor, not only a direct parent (ontology-v2 slice 0c), so a
        path keeps resolving after an intermediate group node is inserted.
        The walk is bounded by :data:`TAXON_ANCESTOR_MAX_DEPTH` and
        cycle-safe, so no visited set is needed."""
        if not segs:
            return True
        for aid, _depth, _axis in self.store.taxon_ancestors(node):
            ref = self.store.get_ref(kind=self.kind, id=aid)
            if ref is None or not resolves_term(ref.meta or {}, segs[-1]):
                continue
            if self._ancestor_matches(aid, segs[:-1]):
                return True
        return False

    def _resolve_path(self, path: str) -> int:
        segs = [p.strip() for p in path.split("/")]
        if any(not p for p in segs):
            raise BadInput(
                f"empty segment in taxon path {path!r}",
                next="path form is 'measurand/temperature' (no leading or doubled '/')",
            )
        cands = self._term_matches(segs[-1])
        hits = (
            [c for c in cands if self._ancestor_matches(c, segs[:-1])]
            if len(segs) > 1
            else cands
        )
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise BadInput(
                f"taxon path {path!r} is ambiguous ({len(hits)} nodes):\n"
                + self._candidate_lines(hits),
                next=(
                    'use a longer path or a handle: get {"path": "taxon/get", "id": "tn<id>"}'
                    if len({self._path_label(h) for h in hits}) > 1
                    else "same path: pick by definition and use its handle: "
                    'get {"path": "taxon/get", "id": "tn<id>"}'
                ),
            )
        near = cands or [
            r.id
            for r, _rank in self.store.search_refs_lexical(
                q=segs[-1], kind=self.kind, limit=5
            )
        ]
        msg = f"no taxon matches {path!r}"
        if near:
            msg += "; near candidates:\n" + self._candidate_lines(near)
        raise NotFound(
            msg,
            next='search {"t": "taxon", "q": "..."} to find the node, then use its handle',
        )

    # ── put: dedup ──────────────────────────────────────────────────

    def put(
        self,
        *,
        # Declare both prose spellings so dispatch leaves body for the title.
        title: str | None = None,
        body: str | None = None,
        text: str | None = None,
        dedup: bool | None = None,
        auto_refresh_days: int | None = None,
        meta: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Response:
        """Create a node. ``meta=`` is declared explicitly (not read from
        ``**_kw``) so the dispatch strictness gate, which only inspects
        explicit parameters, lets it through. Unless ``dedup=False``, a likely duplicate (same
        name/alias — a shared slug alone does not count — or an embedding
        neighbour within ``DEDUP_MAX_DISTANCE`` when an embedder answers)
        is refused naming the
        existing node, and a near sibling under the ``link=`` parent is
        refused as a definition that does not separate (order in
        :meth:`_mint_checks`); candidates whose dimension explicitly differs
        are never offered (see :func:`_dimension_clash`)."""
        idem_key = _kw.pop("idem_key", None)
        if title is not None:
            if text is not None:
                raise BadInput(
                    'create {"path": "taxon/put"} got both text= and title= — ambiguous',
                    next="use text='<name> — <definition>' or title= with body=, not both",
                )
            text = title if body is None else f"{title} — {body}"
            if not split_name_def(text)[1]:
                raise BadInput(
                    f"title={title!r} has no definition — a taxon needs one",
                    next="text='<name> — <definition>'",
                )
        elif body is not None:
            if text is not None:
                raise BadInput(
                    'create {"path": "taxon/put"} got both text= and body= — ambiguous',
                    next="use text='<name> — <definition>' or title= with body=, not both",
                )
            text = body  # Preserve the dispatch alias for a lone body.
        base_put = super().put  # zero-arg super() can't see self inside create()

        def create() -> Response:
            if dedup is not False and _kw.get("id") is None and text and text.strip():
                self._mint_checks(text, meta, _kw.get("link"), _kw.get("rel"))
            return base_put(
                text=text, auto_refresh_days=auto_refresh_days, meta=meta, **_kw
            )

        if idem_key is not None:
            # ``_mint_checks`` runs INSIDE the keyed scope, not before
            # it: a same-key retry meets the node its first call minted,
            # which is exactly the 'duplicate' the dedup check refuses —
            # the key lookup must answer first (gr658432).
            return self._run_idempotent(idem_key, create)
        return create()

    def _mint_checks(
        self,
        text: str,
        put_meta: dict[str, Any] | None,
        link: Any,
        rel: Any,
        *,
        meta_override: dict[str, Any] | None = None,
        exclude: int | None = None,
        parent_ids: list[int] | None = None,
    ) -> None:
        """Refusals before a put or a definition/alias edit, most specific
        first: an exact name/alias match is a duplicate ("use the
        existing node"); a near sibling is a definition that does not
        separate ("sharpen it against the sibling"); a near non-sibling is
        a duplicate again. Sibling before the embedding leg of dedup, or
        dedup's all-taxa search would claim every near sibling first."""
        self._dedup_check(
            text, put_meta, meta_override=meta_override, exclude=exclude,
            embedding=False,
        )  # fmt: skip
        self._sibling_check(
            text, put_meta, link, rel,
            meta_override=meta_override, exclude=exclude, parent_ids=parent_ids,
        )  # fmt: skip
        self._dedup_check(
            text, put_meta, meta_override=meta_override, exclude=exclude,
            names=False,
        )  # fmt: skip

    def _dedup_check(
        self,
        text: str,
        put_meta: dict[str, Any] | None,
        *,
        meta_override: dict[str, Any] | None = None,
        exclude: int | None = None,
        names: bool = True,
        embedding: bool = True,
    ) -> None:
        if meta_override is not None:
            meta = meta_override
        else:
            meta = self._initial_meta(text, [])
            if put_meta:
                meta = self._merge_put_meta(text, meta, put_meta)
        # File-mirrored nodes only ever suppress each other: a put in
        # namespace N skips candidates outside N, and an unmirrored put
        # skips every mirrored candidate — a repo-dev glossary term can
        # neither merge into a same-named science taxon nor block one
        # (gr548266).
        ns = mirror_namespace(meta)
        reasons: dict[int, str] = {}
        terms = [meta.get("name", ""), *(meta.get("aliases") or [])] if names else []
        for term in terms:
            if str(term).strip():
                for rid in self._identity_matches(str(term)):
                    reasons.setdefault(rid, f"same name/alias as {term!r}")
        # Embedding leg: degrades to lexical-only on a missing or failing
        # embedder (query_vec_for) or a failing vector query.
        name_hits = set(reasons)
        card = self._card_text_for(text, meta)
        embedder = getattr(self.hub, "embedder", None) if embedding else None
        vec = query_vec_for(embedder, card, None)
        if vec is not None:
            try:
                rows = self.store.chunks.search_chunks_semantic(
                    query_vec=vec,
                    kind=self.kind,
                    limit=_DEDUP_SHOW * 2,
                    max_distance=DEDUP_MAX_DISTANCE,
                    card_kinds=("card_combined",),
                )
            except Exception:
                log.warning("taxon dedup: vector leg failed", exc_info=True)
                rows = []
            for _blk, hit, dist in rows:
                reasons.setdefault(
                    hit.id, f"embedding neighbour, cosine distance {dist:.2f}"
                )
        keep: list[int] = []
        a_handle = (
            handle_registry.format_handle(self.kind, exclude) if exclude else None
        )
        for rid in reasons:
            if rid == exclude:
                continue
            ref = self.store.get_ref(kind=self.kind, id=rid)
            if ref is None or mirror_namespace(ref.meta or {}) != ns:
                continue
            if not _dimension_clash(meta, ref.meta or {}) and (
                rid in name_hits
                or not explicitly_distinguished(
                    meta,
                    ref.meta or {},
                    a_handle=a_handle,
                    b_handle=handle_registry.format_handle(self.kind, rid),
                )
            ):
                # An exact identity hit is a duplicate even when the
                # put excludes the node; a boundary-named embedding neighbour
                # is a deliberate distinction, not a duplicate (gr720773).
                keep.append(rid)
        if not keep:
            return
        lines = [f"{self._candidate_lines([r])}  <- {reasons[r]}" for r in keep]
        raise BadInput(
            f"taxon {meta.get('name')!r} looks like an existing node:\n"
            + "\n".join(lines[:_DEDUP_SHOW]),
            next=(
                "use the existing node, or repeat the put with dedup=False to "
                "mint a distinct one anyway (a different dimension_kind/"
                "si_vector also avoids this check). For a distinct embedding "
                "neighbour, name it by handle, name or alias in meta.excludes."
            ),
        )

    def _sibling_check(
        self,
        text: str,
        put_meta: dict[str, Any] | None,
        link: Any,
        rel: Any,
        *,
        meta_override: dict[str, Any] | None = None,
        exclude: int | None = None,
        parent_ids: list[int] | None = None,
    ) -> None:
        """Nearest-sibling refusal: a node minted with ``link=<parent>``,
        ``rel='specialises'`` is compared with that parent's existing
        children; one whose definition card is too similar is refused with
        its handle + path. A sibling named in the put's ``includes``/
        ``excludes`` (or naming the put there) is explicitly distinguished
        and never refuses (gr720773). The create-time link carries no
        ``meta.axis``, so
        every child of the parent is compared (an axis-blind superset of
        "same axis"); ``dedup=False`` overrides. Embedding leg when an
        embedder answers (siblings not yet embedded are simply not seen);
        :func:`lexical_overlap` on definitions only when it is down."""
        if parent_ids is not None:  # edit: the node's own parents
            parents = parent_ids
        elif rel == "specialises" and isinstance(link, str) and link.strip():
            try:
                parents = [self._resolve_spec(link)]
            except (BadInput, NotFound):
                return  # the create path reports a bad target itself
        else:
            return
        if not parents:
            return
        parent = parents[0]
        siblings = sorted(
            {
                c
                for p in parents
                for c, _ax in self.store.taxon_children(p)
                if c != exclude
            }
        )
        if not siblings:
            return
        if meta_override is not None:
            meta = meta_override
        else:
            meta = self._initial_meta(text, [])
            if put_meta:
                meta = self._merge_put_meta(text, meta, put_meta)
        card = self._card_text_for(text, meta)
        reasons: dict[int, str] = {}
        vec = query_vec_for(getattr(self.hub, "embedder", None), card, None)
        if vec is not None:
            try:
                rows = self.store.chunks.search_chunks_semantic(
                    query_vec=vec,
                    kind=self.kind,
                    limit=_DEDUP_SHOW * 2,
                    max_distance=SIBLING_MAX_DISTANCE,
                    include_ref_ids=siblings,
                    card_kinds=("card_combined",),
                )
            except Exception:
                log.warning("taxon sibling check: vector leg failed", exc_info=True)
                rows = []
            for _blk, hit, dist in rows:
                reasons[hit.id] = f"embedding similarity, cosine distance {dist:.2f}"
        refs = {sid: self.store.get_ref(kind=self.kind, id=sid) for sid in siblings}
        if vec is None:  # embedder down: word overlap on definitions only
            mine = str(meta.get("definition") or "")
            for sid, ref in refs.items():
                if ref is None:
                    continue
                score = lexical_overlap(
                    mine, str((ref.meta or {}).get("definition") or "")
                )
                if score >= SIBLING_MIN_OVERLAP:
                    reasons[sid] = f"word overlap {score:.2f}"
        ns = mirror_namespace(meta)
        a_handle = (
            handle_registry.format_handle(self.kind, exclude) if exclude else None
        )
        keep = [
            r
            for r in reasons
            if (ref := refs.get(r)) is not None
            and mirror_namespace(ref.meta or {}) == ns
            and not _dimension_clash(meta, ref.meta or {})
            and not explicitly_distinguished(
                meta,
                ref.meta or {},
                a_handle=a_handle,
                b_handle=handle_registry.format_handle(self.kind, r),
            )
        ]
        if not keep:
            return
        handle, name = self._node_label(parent)
        lines = [f"{self._candidate_lines([r])}  <- {reasons[r]}" for r in keep]
        raise BadInput(
            f"taxon {meta.get('name')!r} reads like an existing sibling under "
            f"{handle} {name}:\n" + "\n".join(lines[:_DEDUP_SHOW]),
            next=(
                "use the sibling (or add your wording as its alias); if it is "
                "truly distinct, name the sibling by handle, name or alias in "
                "meta.excludes, or repeat the put with dedup=False"
            ),
        )

    # ── search: under= / axis= / depth= facets ──────────────────────

    def search(
        self,
        *,
        q: str | None = None,
        under: str | int | list[str] | None = None,
        axis: str | None = None,
        depth: int | None = None,
        page_size: int = 10,
        page: int = 1,
        **_kw: Any,
    ) -> Response:
        """Hybrid search; ``under=`` restricts to the descendants of a node
        (excluding it), ``axis=`` to edges with that ``meta.axis``,
        ``depth=N`` to <= N hops. With ``q=`` the ranked hits are intersected
        with that set; without it the set is listed by depth then name."""
        q = fold_match_all_q(q)
        if under is not None and _kw.get("view") == "count":
            raise BadInput(
                "under= is not supported with view='count' on taxon search",
                next='search {"t": "taxon", "view": "count", "q": "<term>"}',
            )
        if under is None:
            if axis is not None or depth is not None:
                raise BadInput(
                    "axis=/depth= only apply with under=",
                    next='search {"t": "taxon", "under": "taxon:42", "axis": "method", "depth": 2}',
                )
            if self._no_name_match(q, page, _kw):
                # Nothing matched by name: the semantic padding is a guess,
                # so cap it and say so (gr477801).
                resp = super().search(
                    q=q, page_size=min(int(page_size), _NEAREST_CAP), page=page, **_kw
                )
                if resp.body.startswith("no "):
                    return resp
                return Response(
                    body=f"no taxon named {q!r}; nearest by meaning:\n{resp.body}",
                    cost=resp.cost,
                )
            resp = super().search(q=q, page_size=page_size, page=page, **_kw)
            return self._exact_first(resp, q, page, None)
        if axis is not None and (not isinstance(axis, str) or not axis.strip()):
            raise BadInput(
                f"axis must be a non-empty string, got {axis!r}",
                next="axis='composition'",
            )
        if depth is not None and (
            isinstance(depth, bool) or not isinstance(depth, int) or depth < 1
        ):
            raise BadInput(
                f"depth must be a positive integer, got {depth!r}",
                next="depth=2 (at most two hops below under=)",
            )
        if isinstance(under, list):
            raise BadInput(
                "the taxon kind takes one under=, not a list",
                next='a list under= intersects instances: search {"t": "finding", "under": []}',
            )
        root = self._resolve_live_ref(self._resolve_spec(under))
        best: dict[int, int] = {}
        for rid, d, _ax in self.store.taxon_descendants(
            root.id, axis=axis, max_depth=depth
        ):
            best[rid] = min(d, best.get(rid, d))
        ids = list(best)
        inc = _kw.pop("include_ref_ids", None)
        if inc is not None:
            ids = [i for i in ids if i in set(inc)]
        handle, name = self._node_label(root.id)
        scope = f"under {handle} {name}" + (f" axis={axis}" if axis else "")
        scope += f" depth<={depth}" if depth else ""
        if not ids:
            return Response(body=f"no taxa {scope}")
        if q is not None and q.strip():
            resp = super().search(
                q=q,
                include_ref_ids=ids,
                page_size=page_size,
                page=page,
                **_kw,
            )
            resp = self._exact_first(resp, q, page, set(ids))
            return Response(body=f"# {scope}\n{resp.body}", cost=resp.cost)
        rows = []
        for rid in ids:
            ref = self.store.get_ref(kind=self.kind, id=rid)
            nm = str((ref.meta or {}).get("name") or ref.title) if ref else ""
            rows.append((best[rid], nm.lower(), rid))
        rows.sort()
        start = max(0, (int(page) - 1) * int(page_size))
        window = rows[start : start + int(page_size)]
        lines = [f"# {len(rows)} taxa {scope}"]
        if len(rows) > len(window) or page > 1:
            lines[0] += f" (rows {start + 1}-{start + len(window)})"
        lines += [f"{self._hop_line(rid)}  [depth {d}]" for d, _n, rid in window]
        return Response(body="\n".join(lines))

    def _no_name_match(self, q: str | None, page: int, kw: dict[str, Any]) -> bool:
        """True when ``q`` names no node exactly (name/alias — a slug-only
        hit is not a name, gr722401) and the lexical leg
        (title + definition card) finds nothing — i.e. any hit would be
        semantic-only. Reuses ``mode='lexical'`` rather than a score cutoff."""
        if not q or not q.strip() or int(page) != 1:
            return False
        if self._identity_matches(q):
            return False
        lex = super().search(
            q=q,
            page_size=1,
            **{k: v for k, v in kw.items() if k != "mode"},
            mode="lexical",
        )
        return lex.body.startswith("no ")

    def _exact_first(
        self, resp: Response, q: str | None, page: int, scope: set[int] | None
    ) -> Response:
        """Page 1 leads with nodes whose name/alias equals ``q`` — hybrid
        ranking can put 'Tensile yield strength' above 'Yield' (gr460338).
        A slug-only hit (``DimeNet`` vs ``DimeNet++``) is not exact and
        ranks normally instead (gr722401)."""
        if not q or not q.strip() or int(page) != 1:
            return resp
        hits = [h for h in self._identity_matches(q) if scope is None or h in scope]
        if not hits:
            return resp
        lead = "exact: " + "; ".join(
            "{} {} ({})".format(*self._node_label(h), self._path_label(h)) for h in hits
        )
        return Response(body=f"{lead}\n{resp.body}", cost=resp.cost)

    # ── edit: sharpen the descriptive keys of an existing node ──────

    def edit(
        self,
        *,
        id: str | int | None = None,
        meta: dict[str, Any] | None = None,
        text: str | None = None,
        mode: str | None = None,
        dedup: bool | None = None,
        **_kw: Any,
    ) -> Response:
        """``edit(kind='taxon', id=, meta={...})`` changes the descriptive
        keys (``definition``, ``aliases``, ``includes``, ``excludes``) of an
        existing node, through the same validation as put, and re-cards it
        (DELETE + INSERT of the ord -1 card, so the embedding re-runs).
        ``canonical_unit``/``display_unit`` edit only while no live
        ``measures`` row pins the node (slice 0b, gr504804); a unit patch
        must keep the unit coherent with the stored ``si_vector`` (slice
        0a). Name, status, dimension and the contract are not editable here.
        A changed definition is re-checked against other nodes and the
        node's siblings (itself excluded); ``dedup=False`` overrides, as on
        put."""
        if mode not in (None, "find-replace"):  # find-replace = the verb default
            raise BadInput(
                f'create {{"path": "taxon/edit"}} has no mode={mode!r}',
                next='omit mode=: create {"path": "taxon/edit", "id": "<N>", "meta": {}}',
            )
        _kw.pop("verdict", None)  # the edit verb sends its default on every call
        if _kw:
            raise BadInput(
                f'create {{"path": "taxon/edit"}} does not accept {sorted(_kw)!r}',
                next="accepted: id=, meta=, dedup=",
            )
        if id is None:
            raise BadInput(
                'create {"path": "taxon/edit"} requires id=',
                next='create {"path": "taxon/edit", "id": "tn42", "meta": {"excludes": ["x (see tn7)"]}}',
            )
        if text is not None:
            raise BadInput(
                'create {"path": "taxon/edit"} takes meta=, not text=',
                next='create {"path": "taxon/edit", "id": "<N>", "meta": {"definition": "<genus + differentia>"}}',
            )
        if not meta or not isinstance(meta, dict):
            raise BadInput(
                'create {"path": "taxon/edit"} requires meta={...}',
                next="meta keys: " + ", ".join(sorted(EDITABLE_KEYS | _UNIT_KEYS)),
            )
        bad = sorted(set(meta) - EDITABLE_KEYS - _UNIT_KEYS)
        if bad:
            raise BadInput(
                f"taxon meta key {bad[0]!r} cannot be edited",
                next="editable: " + ", ".join(sorted(EDITABLE_KEYS | _UNIT_KEYS)),
            )
        ref = self._resolve_live_ref(self._resolve_spec(id))
        if set(meta) & _UNIT_KEYS:
            # Slice 0b: unit keys edit only while no live measures row would
            # be silently re-read under the new unit (gr504804; the rebase of
            # live rows is NOT built — ontology-v2 open question 5).
            n = self.store.live_measure_count(ref.id)
            if n:
                handle, name = self._node_label(ref.id)
                raise BadInput(
                    f"{handle} {name}: canonical_unit/display_unit is frozen — "
                    f"{n} live measures row(s) store values in "
                    f"{(ref.meta or {}).get('canonical_unit')!r}",
                    next=(
                        f"the {n} row(s) would have to be re-based first — a "
                        "supersede-per-row pass (measures are append-only; the "
                        "bulk rebase is ontology-v2 open question 5, not built)"
                    ),
                )
        if "definition" in meta and not (
            isinstance(meta["definition"], str) and meta["definition"].strip()
        ):
            raise BadInput(
                "definition must be a non-empty string",
                next="meta={'definition': '<genus + differentia>'}",
            )
        merged = validate_taxon_meta(
            {**(ref.meta or {}), **meta},
            check_si_unit=bool(
                {"canonical_unit", "si_vector", "dimension_kind"} & set(meta)
            ),
        )
        patch = {k: merged[k] for k in meta}
        if "definition" in patch:
            patch["definition"] = patch["definition"].strip()
        merged = {**merged, **patch}
        # aliases feed both the name dedup and the card, so they re-check too
        if ("definition" in patch or "aliases" in patch) and dedup is not False:
            self._mint_checks(
                "",
                None,
                None,
                None,
                meta_override=merged,
                exclude=ref.id,
                parent_ids=[p for p, _ax in self.store.taxon_parents(ref.id)],
            )
        with self.store.tx() as conn:
            self.store.update_ref(ref.id, meta_patch=patch, conn=conn)
            self.store.chunks.upsert_card_combined(
                ref.id,
                taxon_card_text(
                    str(merged.get("name") or ref.title),
                    str(merged.get("definition") or ""),
                    merged.get("aliases"),
                ),
                conn=conn,
            )
        handle, name = self._node_label(ref.id)
        # ref_id carries the handler-resolved node to the dispatch-level
        # mention sync: a path-form id ('measurand/temperature') resolves
        # nowhere in its cite-key lookup (gr746600).
        return Response(
            body=f"edited {handle} {name}: {', '.join(sorted(patch))}",
            ref_id=ref.id,
        )

    # ── link: meta= (edge axis) ─────────────────────────────────────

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
        """Add/remove a link; ``meta=`` (add only) lands on the edge, with
        ``axis`` (when present) a non-empty string and other keys free.
        ``reason=`` is the kwarg spelling of ``meta={'reason': …}``
        (:func:`merge_link_reason`, gr626896)."""
        if meta is not None:
            if mode != "add":
                raise BadInput(
                    "meta= only applies when adding a link",
                    next="drop meta=, or use mode='add'",
                )
            if not isinstance(meta, dict):
                raise BadInput(
                    "meta= must be an object", next="meta={'axis': 'composition'}"
                )
            axis = meta.get("axis")
            if "axis" in meta and (not isinstance(axis, str) or not axis.strip()):
                raise BadInput(
                    f"meta.axis must be a non-empty string, got {axis!r}",
                    next="meta={'axis': 'composition'}",
                )
        meta = merge_link_reason(meta, reason, mode=mode)
        if isinstance(target, str) and target.startswith("taxon:"):
            # path-form target ('taxon:measurand/temperature') -> numeric id
            target = f"taxon:{self._resolve_spec(target)}"
        return self._link(id=id, target=target, mode=mode, rel=rel, meta=meta)

    # ── get: view='path', id='/unrooted' ────────────────────────────

    def get(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        view: str | None = None,
        q: str | None = None,
        sort: str | None = None,
        cross: list[str] | None = None,
        # ``view='meta'``'s descendant set (``args={'under': …}``); declared
        # so the extras gate accepts it on this verb.
        under: str | int | None = None,
        # ``view='diff'``'s sha (``args={'since': <sha>}``) — forwarded to
        # the base dispatch; declared so the extras gate accepts it here.
        since: str | int | None = None,
        # ``id='/coverage'``'s review window (``args={'days': N}``);
        # declared so the extras gate accepts it on this verb.
        days: str | int | None = None,
        **_kw: Any,
    ) -> Response:
        """``view='path'`` / ``view='facets'`` (``args={'sort': …, 'cross':
        […]}``) / ``view='meta'`` (one row per node — id, name, slug,
        display_unit, required_conditions, axis — over a single node, an
        ``id=[…]`` list, or every descendant of ``under=``) on a concrete
        node; ``view='children'`` (the same columns over one parent's direct
        children); ``id='/coverage'`` (the review-window stamp coverage by
        kind); otherwise the generic numeric-ref get."""
        if (r := self._route_find(id=id, view=view, q=q)) is not None:
            return r
        if view == "meta":
            return self._render_meta_inventory(id=id, under=under)
        if under is not None:
            raise BadInput(
                'under= applies to get {"path": "taxon/get", "view": "meta"} only',
                next='get {"path": "taxon/get", "view": "meta", "under": "tn42"}',
            )
        if isinstance(id, str) and id == "/coverage":
            # gr572708: this branch returns ahead of the base dispatch,
            # so it runs the shared ``/<x>`` view= refusal itself.
            self._check_list_id_view(id, view)
            return self._render_coverage(days=days, page=_kw.get("page"))
        if days is not None:
            raise BadInput(
                'days= applies to get {"path": "taxon/get", "id": "/coverage"} only',
                next='get {"path": "taxon/get", "id": "/coverage", "days": 30}',
            )
        if isinstance(id, list) and view != "children":
            id = [self._resolve_spec(i) if isinstance(i, str) else i for i in id]
            if view == "facets":
                return self._get_batch_view(
                    self._coerce_ids(id, view=view),
                    view=view,
                    sort=sort,
                    cross=cross,
                    **_kw,
                )
        if isinstance(id, str) and not id.startswith("/"):
            id = self._resolve_spec(id)
        concrete = (
            id is not None
            and not isinstance(id, list)
            and not (isinstance(id, str) and id.startswith("/"))
        )
        if (sort is not None or cross is not None) and view != "facets":
            raise BadInput(
                "sort=/cross= only apply with view='facets'",
                next='get {"path": "taxon/get", "id": "tn12", "view": "facets", "sort": "recent"}',
            )
        if view == "children":
            if id is None or isinstance(id, list):
                raise BadInput(
                    "view='children' needs one parent id",
                    next='get {"path": "taxon/get", "id": "measurand", "view": "children"}',
                )
            return self._render_meta_inventory(id=None, under=id, direct=True)
        if concrete and view == "path":
            return self._render_path_view(self._resolve_live_ref(self._coerce_id(id)))
        if concrete and view == "facets":
            from precis.taxonomy.facets import render_facets

            ref = self._resolve_live_ref(self._coerce_id(id))
            handle, name = self._node_label(ref.id)
            return Response(
                body=render_facets(
                    self.store, ref.id, f"{handle} {name}", sort=sort, cross=cross
                )
            )
        if concrete and view is not None and view not in _BASE_VIEWS:
            raise Unsupported(
                f"unknown view {view!r} for the taxon kind",
                options=["path", "facets", "children", *_BASE_VIEWS],
                next=(
                    "view='path' (chains up to the start nodes) "
                    "· view='facets' (counts per axis of the instances beneath) "
                    "· view='children' (meta table over direct children) "
                    "· links, log, raw (generic)"
                ),
            )
        return super().get(id=id, view=view, q=q, since=since, **_kw)

    def _supported_list_views(self) -> tuple[str, ...]:
        return ("recent", "unrooted", "unmapped", "coverage")

    def _render_coverage(self, *, days: Any = None, page: Any = None) -> Response:
        """``id='/coverage'`` — the share of each kind's live refs whose
        stamp reads considered on a consider act inside the review window
        (``args={'days': N}``, default
        :data:`~precis.graph.garden.candidates.CONSIDERED_DAYS`), broken
        down by reviewing model."""
        from precis.graph.garden.candidates import CONSIDERED_DAYS

        if page is not None and str(page) != "1":
            raise BadInput(
                "id='/coverage' has no pages",
                next='get {"path": "taxon/get", "id": "/coverage", "days": 30}',
            )
        try:
            window = CONSIDERED_DAYS if days is None else int(days)
        except (TypeError, ValueError):
            window = 0
        if window < 1:
            raise BadInput(
                f"days must be a positive integer, got {days!r}",
                next='get {"path": "taxon/get", "id": "/coverage", "days": 30}',
            )
        rows = self.store.considered_coverage(window)
        lines = [f"# review coverage — refs considered in the last {window} day(s)"]
        if not rows:
            lines.append("no live refs")
            return Response(body="\n".join(lines), result_count=0)
        from precis.format import render_agent_table

        lines.append(
            render_agent_table(
                [
                    {
                        "kind": r["kind"],
                        "live": r["live"],
                        "considered": r["considered"],
                        "share": f"{100 * r['share']:.1f}%",
                        "models": (
                            "  ".join(f"{m}: {n}" for m, n in r["by_model"].items())
                            if r["by_model"]
                            else "—"
                        ),
                    }
                    for r in rows
                ],
                schema=["kind", "live", "considered", "share", "models"],
            )
        )
        return Response(body="\n".join(lines), result_count=len(rows))

    def _list_view(self, view: str) -> Response | None:
        if view == "unrooted":
            ids = self.store.taxon_unrooted()
            if not ids:
                return Response(body="every taxon reaches a start node")
            lines = [f"# {len(ids)} taxon(s) reaching no start node"]
            lines += [self._hop_line(rid) for rid in ids]
            return Response(body="\n".join(lines))
        if view == "unmapped":
            ids = self.store.taxon_unmapped()
            if not ids:
                return Response(body="every legacy-seeded taxon has a dimension")
            lines = [f"# {len(ids)} legacy-seeded taxon(s) with no dimension_kind"]
            lines += [self._hop_line(rid) for rid in ids]
            return Response(body="\n".join(lines))
        return super()._list_view(view)

    def _node_label(self, ref_id: int) -> tuple[str, str]:
        """``(handle, name)`` for a node id."""
        from precis.utils import handle_registry

        ref = self.store.get_ref(kind=self.kind, id=ref_id)
        handle = handle_registry.format_handle(self.kind, ref_id)
        if ref is None:
            return handle, "?"
        return handle, str((ref.meta or {}).get("name") or ref.title)

    def _hop_line(self, ref_id: int) -> str:
        """``<handle> <name> — <lede>`` for one node."""
        handle, name = self._node_label(ref_id)
        ref = self.store.get_ref(kind=self.kind, id=ref_id)
        lede = _lede((ref.meta or {}).get("definition", "")) if ref else ""
        return f"{handle} {name} — {lede}" if lede else f"{handle} {name}"

    def _render_path_view(self, ref: Any, *, limit: int = 20) -> Response:
        chains, total, partial = self.store.taxon_paths_report(ref.id, limit=limit)
        handle, name = self._node_label(ref.id)
        out = [f"# {handle} {name} — path"]
        shown = chains or partial
        if not chains:
            out += ["", f"{handle} reaches no start node."]
            if not partial:
                return Response(body="\n".join(out))
            out.append("partial chains (each ends at a node with no parent):")
        for n, chain in enumerate(shown, 1):
            out += ["", f"chain {n}"]
            # chain is node -> ... -> top; render the top first.
            for i in range(len(chain) - 1, -1, -1):
                out.append(self._hop_line(chain[i][0]))
                if i > 0 and chain[i - 1][1]:
                    out.append(f"  ↳ [{chain[i - 1][1]}]")
        if chains and total > len(chains):
            out += ["", f"{total - len(chains)} more chain(s) cut (limit {limit})"]
        return Response(body="\n".join(out))

    def _render_meta_inventory(
        self, *, id: Any, under: str | int | None, direct: bool = False
    ) -> Response:
        """``view='meta'`` — one row per node: handle, name, slug,
        ``display_unit``, ``required_conditions`` and the axis of its
        ``specialises`` edge to its (first) parent — the measurand
        card-fields that used to need prod-psql (gr503059). Bulk via
        ``id=[…]`` (cap :data:`_META_VIEW_CAP`) or every descendant of
        ``under=`` (the same set ``search(under=)`` walks). The children view
        limits that walk to one hop and retains the axis of each edge."""
        from precis.format import render_agent_table

        ids: list[int]
        axes: dict[int, str | None] = {}
        scope = ""
        if under is not None:
            root = self._resolve_live_ref(self._resolve_spec(under))
            seen: dict[int, str | None] = {}
            for rid, _depth, ax in self.store.taxon_descendants(
                root.id, max_depth=1 if direct else None
            ):
                seen.setdefault(rid, ax)
            ids = list(seen)
            axes = seen
            handle, name = self._node_label(root.id)
            scope = f" under {handle} {name}"
        elif isinstance(id, list):
            if len(id) > _META_VIEW_CAP:
                raise BadInput(
                    f"view='meta' id=[...] takes at most {_META_VIEW_CAP} "
                    f"ids, got {len(id)}",
                    next=f"split into calls of {_META_VIEW_CAP} or fewer",
                )
            ids = [self._resolve_live_ref(self._resolve_spec(elem)).id for elem in id]
        elif id is not None:
            ids = [self._resolve_live_ref(self._resolve_spec(id)).id]
        else:
            raise BadInput(
                "view='meta' needs id= or under=",
                next=(
                    'get {"path": "taxon/get", "id": ["<tn…>"], "view": "meta"} or '
                    'get {"path": "taxon/get", "view": "meta", "under": "measurand"}'
                ),
            )
        # Axis on the specialises edge to the node's first parent — the
        # same parent ``_path_label`` walks. For ``under=`` rows the
        # traversal edge already carries it; fall back to the parent
        # edge when it doesn't (or for id= forms).
        for rid in ids:
            if rid not in axes:
                parents = self.store.taxon_parents(rid)
                axes[rid] = parents[0][1] if parents else None
        refs = self.store.fetch_refs_by_ids(ids)
        rows = []
        for rid in ids:
            ref = refs.get(rid)
            if ref is None:
                continue
            meta = ref.meta or {}
            rows.append(
                {
                    "id": handle_registry.format_handle(self.kind, rid),
                    "name": str(meta.get("name") or ref.title),
                    "slug": str(meta.get("slug") or ""),
                    "display_unit": str(meta.get("display_unit") or ""),
                    "required_conditions": ",".join(
                        str(c) for c in (meta.get("required_conditions") or [])
                    ),
                    "axis": axes.get(rid) or "",
                }
            )
        label = "direct children" if direct else "taxon meta"
        head = f"# {len(rows)} {label}{scope}"
        return Response(
            body=head
            + "\n\n"
            + render_agent_table(
                rows,
                schema=[
                    "id",
                    "name",
                    "slug",
                    "display_unit",
                    "required_conditions",
                    "axis",
                ],
            ),
            result_count=len(rows),
        )

    def _render_one(self, ref: Any, tags: Any) -> str:
        meta = ref.meta or {}
        name = meta.get("name") or ref.title
        out = [f"# taxon {ref.id}: {name}"]
        if meta.get("definition"):
            out += ["", meta["definition"]]
        if meta.get("aliases"):
            out += ["", "aka: " + ", ".join(meta["aliases"])]
        for key in BOUNDARY_KEYS:
            if meta.get(key):
                out += ["", f"{key}:"] + [f"- {e}" for e in meta[key]]
        facts = [f"status: {meta.get('status', '?')}"]
        for key in ("dimension_kind", "si_vector", "canonical_unit"):
            if meta.get(key):
                facts.append(f"{key}: {meta[key]}")
        out += ["", "  ".join(facts)]
        if meta.get("start"):
            req = (meta.get("contract") or {}).get("required_keys") or []
            line = "start node"
            if req:
                line += " (requires: " + ", ".join(req) + ")"
            out += ["", line]
        parents = self.store.taxon_parents(ref.id)
        if parents:
            shown = []
            for pid, axis in parents:
                p_handle, p_name = self._node_label(pid)
                shown.append(f"{p_handle} {p_name}" + (f" [{axis}]" if axis else ""))
            out += ["", "specialises: " + ", ".join(shown)]
        n_children = self.store.taxon_child_count(ref.id)
        if n_children:
            out += ["", f"children: {n_children}"]
        if tags:
            out += ["", "tags: " + " ".join(str(t) for t in tags)]
        return "\n".join(out)


__all__ = ["TaxonHandler"]
