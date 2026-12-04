"""Frozen row types and aliases for the store layer.

Mapping from `asyncpg.Record` to these types lives in the per-domain
modules (`refs.py`, `blocks.py`, ...). The types are deliberately
immutable so they can flow through the runtime without anyone mutating
them in place.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from precis.errors import BadInput
from precis.store._axes_vocab import DECLARED_AXES, load_categorizer_axes
from precis.store._tag_filter import PAPER_ACCESS_FILTERS
from precis.utils.callform import render_verb

# ---------------------------------------------------------------------------
# Type aliases — closed vocabularies mirrored from the schema
# ---------------------------------------------------------------------------

Density = Literal["sparse", "medium", "dense"]
CacheFreshness = Literal["pinned", "fresh", "stale", "expired"]
Namespace = Literal["closed", "flag", "open"]
#: Direction of an ``s2_neighbors`` row relative to its ``ref_id`` — 'cites'
#: is this paper's outgoing bibliography, 'cited_by' is papers citing it.
S2Direction = Literal["cites", "cited_by"]
Relation = Literal[
    # Initial migration (0001).
    "related-to",
    "blocks",
    "blocked-by",
    "contradicts",
    "contradicted-by",
    # Phase 7 link CRUD vocabulary. Keep this list in sync with the
    # ``relations`` seed block in ``0001_initial.sql`` so type-checkers
    # catch typos in ``rel=`` kwargs ahead of the FK violation.
    "cites",
    "cited-by",
    "derived-from",
    "derived-into",
    "inspired-by",
    "inspired",
    "rejected-after",
    "supports",
    "supported-by",
    "generalises",
    "specialises",
    "see-also",
    # Provenance migration (0002). Notice references attach to
    # the retracted/corrected/concerning paper via these.
    "retracted-by",
    "retracts",
    "corrected-by",
    "corrects",
    "concern-raised-by",
    "raises-concern-about",
    # fix_gripe job_type — migration 0006. A `kind='job'` with
    # `job_type='fix_gripe'` carries `link='gripe:N' rel='fixes'`.
    "fixes",
    "fixed-by",
    # Dreaming consolidation — migration 0007. A `supersede` merge adds
    # `new --supersedes--> old` (auto-mirrored to `superseded-by`) and
    # soft-deletes the originals. Distinct from `retracts`.
    "supersedes",
    "superseded-by",
    # Draft kind — migration 0032. `draft-of` binds a draft
    # ref 1:1 to its project todo; `snapshot-of` binds a freeze to its
    # draft. Keep in sync with the `relations` seed in 0032.
    "draft-of",
    "has-draft",
    "snapshot-of",
    "has-snapshot",
    # Agentlog kind — migration 0034. `touched` binds an agent-run
    # (kind='agentlog') ref to each chunk it wrote/moved. Symmetric, no
    # inverse (like `related-to`) — one row per edge, surfaced from
    # either end. Keep in sync with the `relations` seed in 0034.
    "touched",
    # Computed chunks — migration 0037. `plots` binds a
    # figure chunk to each data chunk it renders; the one *reactive* edge
    # (editing the data marks the figure stale). Asymmetric, `plotted-by`
    # inverse. Keep in sync with the `relations` seed in 0037.
    "plots",
    "plotted-by",
    # ORCID author node — migration 0039_authored_relation.
    # `authored` binds an author (kind='orcid') ref to each paper ref they
    # wrote; ref-level (both *_pos None), with best-effort author-position
    # meta when known. Asymmetric, `authored-by` inverse. Keep in sync with
    # the `relations` seed in 0039_authored_relation.sql.
    "authored",
    "authored-by",
    # Proposal writing. A proposal-project todo
    # `has-requirement` → the ingested call-for-proposal (`kind='cfp'`);
    # the inverse `requirement-of` lives on the cfp node. The planner
    # follows this edge to inject the requirements into the writing tick.
    # Keep in sync with the `relations` seed in migration 0040.
    "has-requirement",
    "requirement-of",
    # Derived-job lane — migration 0046. A requesting todo
    # `requested` → the derived job (DFT relax / route / compile) it waits
    # on; the job parents on its subject artifact, not the todo, so this
    # link is the only edge back to the intentful requester. The
    # `derived_job_succeeded` evaluator + the failure bubble both follow
    # it. Keep in sync with the `relations` seed in 0046.
    "requested",
    "requested-by",
    # Datasheet ↔ part linkage — migration 0054. A
    # `datasheet` (evidence-role ingested PDF) `datasheet-of` → the `part`
    # it documents; the inverse `has-datasheet` lets the part surface its
    # doc. Asymmetric, auto-mirrored. Keep in sync with the `relations`
    # seed in 0054_datasheet_of_relation.sql.
    "datasheet-of",
    "has-datasheet",
    # Plan kind — migration 0056. `plan-of` binds a `plan`
    # ref 1:1 to its project todo (the reasoning-outline sibling of the
    # draft's `draft-of`); the inverse `has-plan` lives on the project. A
    # project can own both a draft and its plan without collision. Keep in
    # sync with the `relations` seed in 0056_plan_kind.sql.
    "plan-of",
    "has-plan",
    # Concept graph — migration 0063 (reading-prep loop, me690334;
    # supersedes decision 7's objectives-as-todos).
    # Concepts (kind='concept') form a personal knowledge graph.
    # `has-prerequisite` (Y has-prerequisite X ⇒ learn X before Y) is the
    # learning DAG, inverse `prerequisite-of` (X prerequisite-of Y).
    # `analogy-of` / `contrasts-with` are SYMMETRIC semantic edges (no inverse,
    # like `related-to`). `represents` binds a concept to each card that renders
    # it, inverse `represented-by`. Keep in sync with the `relations` seed in
    # 0063_concept_kind.sql.
    "has-prerequisite",
    "prerequisite-of",
    "analogy-of",
    "contrasts-with",
    "represents",
    "represented-by",
    # Quest layer — migration 0065 (``quest-layer`` (git-only)). `serves`
    # binds any work/knowledge node (project/todo/concept/paper/job/draft/
    # structure/sub-quest) to the quest it is in the service of — a DAG of
    # strivings above the ordinary todo tree of deeds. Asymmetric, `served-by`
    # inverse, auto-mirrored. Keep in sync with the `relations` seed in
    # 0065_quest_kind.sql.
    "serves",
    "served-by",
    # Quest DOSSIER — migration 0067 (quest layer, slice 4a). `dossier-of`
    # binds a `draft` 1:1 to the quest whose living research synthesis it is
    # (the loop's rolling context), like a project's `draft-of`. Asymmetric,
    # `has-dossier` inverse, auto-mirrored. Keep in sync with the `relations`
    # seed in 0067_dossier_relation.sql.
    "dossier-of",
    "has-dossier",
    # Quest PAPER — migration 0089. `paper-of` binds a `draft` to the owner
    # (quest, or any dossier-owning process) whose reader-facing paper it
    # is — a projection of the dossier's living synthesis, but a SEPARATE
    # draft from the dossier itself (the dossier is internal thinking
    # substrate; the paper is what a human reads). Modeled 1:1 on
    # `dossier-of`: asymmetric, `has-paper` inverse, auto-mirrored.
    # Resolved read-only by `quest.dossier.paper_ref_id`; nothing yet
    # *creates* the paper draft (me689904).
    # Keep in sync with the `relations` seed in 0089_paper_of_relation.sql.
    "paper-of",
    "has-paper",
    # Argument graph — migration 0080. `entails` is the typed
    # logical edge from an inference node (`memory` tagged `kind:inference`)
    # to its conclusion lemma (`memory` tagged `kind:lemma`) — "A logically
    # yields B, asserted not proven." Premises attach to the inference via
    # the reused `derived-from` (inference derived-from each premise); no
    # new relation needed there. `qualifies` is the
    # caveat → claim-it-bounds edge (a `kind:caveat` memory qualifies the
    # claim it limits); `view='argument'` walks `qualified-by` to surface
    # inherited caveats, never auto-discharging them. Keep in
    # sync with the `relations` seed in 0080_argument_graph_relations.sql.
    "entails",
    "entailed-by",
    "qualifies",
    "qualified-by",
    # Integration ledger — migration 0085 (paper-writing pipeline rung 2,
    # me689904 §"The integration ledger").
    # Disposition of a paper's relationship to a topic dossier `draft`,
    # ridden on the paper→dossier link edge (src=paper, dst=dossier,
    # optionally its section chunk). All four are asymmetric with NO
    # inverse (like `see-also`) — dossier→papers traversal reads
    # `links_for(dossier, direction='in', relation=<one of these>)`.
    # Keep in sync with the `relations` seed in
    # 0085_integration_disposition_relations.sql.
    "cited-in",
    "corroborates",
    "superseded-in",
    "off-topic-for",
    # Draft fork/deep-copy — migration 0088. `copy-of` binds a forked draft
    # (fork_draft: chunks + hierarchy + links copied) to its source; the
    # inverse `has-copy` lives on the source. Asymmetric, auto-mirrored.
    # Keep in sync with the `relations` seed in
    # 0088_draft_copy_of_relation.sql.
    "copy-of",
    "has-copy",
    # Component kind — migration 0093 (``component-kind`` (git-only)).
    # `made-of` binds a `component` (a discrete procurable thing) to the
    # `material` it is made of — the one composition edge v1 ships; the
    # inverse `used-in` lives on the material. Asymmetric, auto-mirrored.
    # Keep in sync with the `relations` seed in 0093_component_kind.sql.
    "made-of",
    "used-in",
    # Component assembly tree — migration 0095
    # (``component-assembly-tree`` (git-only)). `contains` binds a
    # `component` (parent) to each `component` (child) it structurally
    # contains — a BOM edge, orthogonal to `made-of`'s substance
    # composition. Inverse `part-of` lives on the child. Asymmetric,
    # auto-mirrored. Keep in sync with the `relations` seed in
    # 0095_component_contains.sql.
    "contains",
    "part-of",
    # Taproot Phase 2 — evidence-edge role (migration 0094). A
    # `paper` ref `establishes` the `TAPROOT:claim` `finding` hub it originated.
    # The other two evidence roles reuse existing slugs (`corroborates` from
    # 0085, `contradicts` from 0001) — endpoint kinds disambiguate. No
    # inverse: the hub reads via `links_for(direction='in', relation=…)`.
    # Keep in sync with the `relations` seed in
    # 0094_taproot_evidence_relations.sql.
    "establishes",
    # Taproot claim→claim advisory link — migration 0100 (amendment).
    # `refines` (sharper claim hub → coarser claim hub) — link-don't-merge: a
    # reworded/sharpened claim is minted as its own hub and linked to the one
    # it refines, NOT merged into it. NOT an evidence edge — no evidence flows;
    # the fisheye Claims ring surfaces it read-only ("a sharper version exists").
    # No inverse: read both directions via `links_for(direction='in'|'out',
    # relation='refines')`. Keep in sync with the `relations` seed in
    # 0100_taproot_refines_relation.sql.
    "refines",
    # Taproot claim→claim advisory link, second relation — migration 0126
    # (docs/backlog/taproot-atomic-claims.md). `conjunct-of` (atom claim hub
    # → composite claim hub) — a composite claim decomposes into atomic claim
    # hubs, each linked back to the composite it is one conjunct of. Same
    # link-don't-merge / no-evidence-flow shape as `refines`; same direction
    # convention (derived/finer node → coarser node). No inverse: read both
    # directions via `links_for(direction='in'|'out', relation='conjunct-
    # of')`. Keep in sync with the `relations` seed in
    # 0126_taproot_conjunct_of_relation.sql.
    "conjunct-of",
    # Taproot advisory link, third relation — migration 0135. `motivated-by`
    # (hypothesis claim hub → the paper/patent/claim hub that provoked it) is
    # the graph form of a `hypothesis` nanopub's `prov:wasDerivedFrom` +
    # `precis:motivatedBy` provenance. Same link-don't-merge / no-evidence-flow
    # shape and same direction convention as `refines`/`conjunct-of` (derived
    # node → the node it derives from); unlike those two the TARGET may be a
    # paper or patent, not just another hub. Deliberately NOT a `HUB_ROLES`
    # evidence edge — motivation is what prompted a conjecture, never support
    # for it, and `hub_refine` must never widen along it. No inverse: read both
    # directions via `links_for(direction='in'|'out',
    # relation='motivated-by')`. Keep in sync with the `relations` seed in
    # 0135_taproot_motivated_by_relation.sql.
    "motivated-by",
    # Taproot claim→claim advisory link, fourth relation — migration 0203
    # (the "X because Y" causal split). `explains` (explaining claim hub →
    # explained claim hub) carries the structure between the two atoms of a
    # causal sentence; same link-don't-merge / no-evidence-flow shape as
    # `refines`/`conjunct-of` and never an input to derive_evidence, trust or
    # the cite fallback. No inverse: read both directions via
    # `links_for(direction='in'|'out', relation='explains')`. Keep in sync
    # with the `relations` seed in 0186_taproot_explains_relation.sql.
    "explains",
    # Acquisition-mode findings — migration 0105. `awaits-evidence` binds
    # a `finding` (STATUS:acquiring) to each `DREAM:acquire` paper stub its
    # `wants=` descriptors minted; the chase worker polls the linked stubs
    # and grounds the finding once one gains chunks. No inverse: the finding
    # reads its stubs via `links_for(finding, direction='out',
    # relation='awaits-evidence')`. Keep in sync with the `relations` seed
    # in 0105_awaits_evidence_relation.sql.
    "awaits-evidence",
    # Patent-family stubbing — migration 0115
    # (patent-evidence-parity Phase 2). `same-family-as`
    # binds a patent stub ref (biblio meta only) to the family's current
    # publication-date representative. SYMMETRIC, no inverse — read via
    # `links_for(direction='both')`. Keep in sync with the `relations`
    # seed in 0115_patent_family_relation.sql.
    "same-family-as",
    # Non-blocking disagreement — migration 0151 (Part 1 of the
    # `disputes`/`contradicts` split). `disputes` (source artifact →
    # the artifact it appears to conflict with): a free-to-file open
    # question — never blocks publication, resolved only by adjudication
    # (Part 2), which alone may derive a blocking `contradicts`.
    # Claim-hub↔claim-hub pairs write through `taproot.hub.link_claims`;
    # other shapes (e.g. a paper passage vs a hub, filed by regrounding)
    # use the generic door. Asymmetric, NO inverse (the `refines`
    # convention): read both directions with direct src/dst SQL. After
    # 0150, `contradicts` is adjudication-derived only in the claim
    # graph (memory↔memory keeps its own use); write doors reject it.
    # Keep in sync with the `relations` seed in 0151_disputes_relation.sql.
    "disputes",
    # Quest dialectic measurement ruling — migration 0142. `tests`
    # (measurement pathway → hypothesis finding): the source computed
    # pathway executed the target hypothesis's pre-registered
    # discriminating experiment (minted by
    # `quest/rulings.py::mint_measurement_rulings`, code-only). NOT an
    # evidence edge — sim rulings settle internal hypotheses only, never
    # nanopub evidence. Asymmetric, no inverse (the
    # `refines`/`motivated-by` convention). Keep in sync with the
    # `relations` seed in 0142_quest_tests_relation.sql.
    "tests",
    # Attached-models edge — migration 0153. `analyzed-by` (design/block →
    # analysis finding/estimate with fidelity + validity scope; links.meta
    # {sha, at} pins the analyzed design version) ↔ `analysis-of`. Written
    # by CadHandler.link; staleness watched by the `analysis-stale`
    # condition probe. Keep in sync with the `relations` seed in
    # 0153_analyzed_by_relation.sql.
    "analyzed-by",
    "analysis-of",
    # Make-tree alignment — migration 0154. `made-by` (design/block →
    # make-tree ref, or chunk-scoped to one mk step; many-to-many by
    # design) ↔ `makes`. Written by CadHandler.link; rendered per-step by
    # MakeHandler. Keep in sync with 0154_make_kind_and_made_by.sql.
    "made-by",
    "makes",
    # Realization edge — migration 0156. `realized-by` (design/block → the
    # thing that makes it real: a procurable `component`, a manufacturing
    # mode, a synthesized molecule; many candidates legal) ↔ `realizes`.
    # First writer: CadHandler's catalog-part sync (links.meta.catalog
    # marks the managed rows). Keep in sync with 0156_realizes_relation.sql.
    "realized-by",
    "realizes",
    # Taxon membership — migration 0173. `instance-of` (a ref → the taxon it
    # is a member of) ↔ `has-instance`. Keep in sync with 0173_taxon_kind.sql.
    "instance-of",
    "has-instance",
    # Measure evidence — migration 0187. `quantifies` (a paper chunk → the
    # measurand taxon it states a number for; one shared edge per chunk and
    # measurand, the span lives on the measure row) ↔ `quantified-by`.
    # Written by `insert_measure` through `add_link`. Keep in sync with
    # 0187_measures.sql.
    "quantifies",
    "quantified-by",
    # Reviewed non-duplicate pairs — migrations 0205 and 0340. `kept-distinct`
    # applies to any two refs (including findings) reviewed as possible
    # duplicates but deliberately kept separate; `links.meta.reason`
    # carries the why. SYMMETRIC, no inverse — read via
    # `links_for(direction='both')`. Keep in sync with the `relations`
    # description in 0341_kept_distinct_reviewed_pairs.sql.
    "kept-distinct",
    # Part-selection memory → part/component, migration 0259. No inverse;
    # rejects requires links.meta.reason so the rejected candidate stays useful.
    "selects",
    "rejects",
    # Consideration verdicts — migration 0320 (me626852, gr662069).
    # `considered` (scope memory/question → judged source) carries the
    # CURRENT verdict block in links.meta {verdict, reason, depth,
    # checked_at, scope_sha, source_sha, judgments}; every judgment also
    # lands an append-only `considerations` row. No inverse: read
    # incoming edges via `links_for(direction='in', relation='considered')`.
    # Keep in sync with the `relations` seed in
    # 0320_consideration_verdicts.sql.
    "considered",
]
# Keep in sync with the ``actors`` seed rows (0001_initial.sql, plus
# 0004_finding_and_queue_family.sql for ``chase`` and
# 0127_seed_worker_actors.sql for ``dream``/``weave``/``orcid``): every
# slug here must exist in ``actors`` — ``set_by`` columns FK into it.
# ``chase`` is the citation-chase worker's actor; ``dream`` is the dreaming
# worker; ``weave`` is the quest weave pass; ``orcid`` is the ORCID
# author-discovery stub minter.
ActorSlug = Literal["agent", "user", "system", "chase", "dream", "weave", "orcid"]


# Built-in inverse relations — the static typo-safety reference for the
# CORE relations, mirrored from the ``relations`` seed block in
# ``migrations/0001_initial.sql`` (the ``relations.inverse_slug`` column).
# NOTE (gripe 160213): this dict is NO LONGER the runtime authority for the
# ``links_for`` inverse rewrite — ``Store.inverse_relation`` reads
# ``relations.inverse_slug`` from the DB, so PLUGIN relations mirror on read
# too (this dict never knew them). Kept as the built-in reference (like the
# ``Relation`` literal) + what a few tests assert against; keep it in sync with
# the seed for the built-ins, but new plugin relations only need the DB column.
# Symmetric relations
# (``related-to``) are NOT in this map — the bidirectional query in
# :meth:`Store.links_for` (direction='both') already surfaces them
# from either side, and inserting both directions would just produce
# duplicate rows the renderer would have to dedupe.
#
# Asymmetric relations *with* a documented inverse get auto-mirrored
# at write time so that ``links_for(B, relation='cited-by',
# direction='out')`` returns the right rows without the agent having
# to remember to also pass ``direction='in'``. The MCP critic
# flagged the missing inverse rows as the cause of "who cites me?"
# filters returning empty.
#
# ``see-also`` is asymmetric *and* has no inverse (NULL in the
# schema): it's a one-way pointer "for context" with no reverse
# semantic. Not in this map.
_INVERSE_RELATIONS: dict[str, str] = {
    "blocks": "blocked-by",
    "blocked-by": "blocks",
    "contradicts": "contradicted-by",
    "contradicted-by": "contradicts",
    "cites": "cited-by",
    "cited-by": "cites",
    "inspired-by": "inspired",
    "inspired": "inspired-by",
    "derived-from": "derived-into",
    "derived-into": "derived-from",
    "supports": "supported-by",
    "supported-by": "supports",
    "generalises": "specialises",
    "specialises": "generalises",
    "retracted-by": "retracts",
    "retracts": "retracted-by",
    "corrected-by": "corrects",
    "corrects": "corrected-by",
    "concern-raised-by": "raises-concern-about",
    "raises-concern-about": "concern-raised-by",
    "supersedes": "superseded-by",
    "superseded-by": "supersedes",
    "draft-of": "has-draft",
    "has-draft": "draft-of",
    "snapshot-of": "has-snapshot",
    "has-snapshot": "snapshot-of",
    "authored": "authored-by",
    "authored-by": "authored",
    "has-requirement": "requirement-of",
    "requirement-of": "has-requirement",
    "requested": "requested-by",
    "requested-by": "requested",
    "datasheet-of": "has-datasheet",
    "has-datasheet": "datasheet-of",
    "plan-of": "has-plan",
    "has-plan": "plan-of",
    # Concept graph (0062). `analogy-of` / `contrasts-with` are symmetric →
    # deliberately NOT here (like `related-to`; direction='both' surfaces them).
    "has-prerequisite": "prerequisite-of",
    "prerequisite-of": "has-prerequisite",
    "represents": "represented-by",
    "represented-by": "represents",
    # Quest layer (0065). `serves` / `served-by` auto-mirror so a quest's
    # inbound-service graph (`links_for(quest, relation='served-by')`) is
    # reachable without the caller flipping direction.
    "serves": "served-by",
    "served-by": "serves",
    "dossier-of": "has-dossier",
    "has-dossier": "dossier-of",
    "paper-of": "has-paper",
    "has-paper": "paper-of",
    # Argument graph (0080).
    "entails": "entailed-by",
    "entailed-by": "entails",
    "qualifies": "qualified-by",
    "qualified-by": "qualifies",
    # Draft fork/deep-copy (0088).
    "copy-of": "has-copy",
    "has-copy": "copy-of",
    # Component kind (0093).
    "made-of": "used-in",
    "used-in": "made-of",
    # Component assembly tree (0095).
    "contains": "part-of",
    "part-of": "contains",
    # Attached models (0153).
    "analyzed-by": "analysis-of",
    "analysis-of": "analyzed-by",
    # Make-tree alignment (0154).
    "made-by": "makes",
    "makes": "made-by",
    # Realization (0156).
    "realized-by": "realizes",
    "realizes": "realized-by",
    "instance-of": "has-instance",
    "has-instance": "instance-of",
    # Measure evidence (0187).
    "quantifies": "quantified-by",
    "quantified-by": "quantifies",
}


# ---------------------------------------------------------------------------
# Row types
# ---------------------------------------------------------------------------


#: PG renders a discrete int4range canonically as ``[lo,hi)``.
_INT4RANGE_RE = re.compile(r"\[(-?\d+),(-?\d+)\)")

#: Shown on a one-page-PDF paper's read views and stamped on evidence edges
#: grounded in it (gr372863). ``Ref.is_one_page_pdf`` decides when.
ONE_PAGE_COVERAGE_NOTE = (
    "ONE-PAGE SOURCE - the ingested PDF is a single page (likely a publisher "
    "preview): methods, results and caveats are not in the corpus, so this "
    "supports at most what the abstract and opening say"
)


@dataclass(frozen=True, slots=True)
class Ref:
    """A ref row from the v2 ``refs`` table.

    ``id`` maps to the v2 ``ref_id`` column (the rename happened in
    ``migrations/0001_initial.sql``). ``slug`` is populated by a
    correlated subquery against ``ref_identifiers`` with
    ``id_kind='cite_key'`` — the convention every slug-addressed kind
    uses in v2 (the slug column itself was dropped). Numeric kinds (memory/todo/gripe/anki)
    have no ``ref_identifiers`` row so ``slug`` is ``None``.
    """

    id: int
    kind: str  # FK to kinds.slug
    slug: str | None  # populated from ref_identifiers id_kind='cite_key'
    title: str
    provider: str | None  # FK to providers.slug
    meta: dict[str, Any]
    created_at: datetime
    updated_at: datetime
    retired_at: datetime | None
    # v2-new fields. All optional with sensible defaults so existing
    # call sites that don't know about them (everything but the v2
    # ingest path) continue to work unchanged.
    set_by: str | None = None  # FK to actors.slug
    authors: list[dict[str, Any]] | None = None
    year: int | None = None
    human_verified_at: datetime | None = None
    human_verified_by: str | None = None
    human_verified_note: str | None = None
    retraction_status: str | None = None
    retracted_at: datetime | None = None
    retraction_reason: str | None = None
    retraction_url: str | None = None
    retraction_checked_at: datetime | None = None
    pdf_sha256: str | None = None
    pdf_pages: str | None = None  # PG int4range as text
    pdf_role: str | None = None
    # Migration 0011 / Model A relevance decay. NULL on auto_refresh_days
    # means the ref is permanent (default). When set, the ref's weight
    # piecewise-decays over an N-day window from refreshed_at; touchable
    # via store.touch_ref().
    auto_refresh_days: int | None = None
    refreshed_at: datetime | None = None
    # Migration 0013 / todo-tree. NULL for refs not in a tree (everything
    # but todo branches/leaves today). Self-referencing FK with ON DELETE
    # SET NULL — orphaned children survive parent deletion. Cycle / depth
    # / level-gradient guards live in ``todo/guards.py`` and run
    # at write time.
    parent_id: int | None = None
    # Migration 0014 / Slice 4 priority column. 1..10 inclusive. NULL =
    # "use the default at sort time" (5). 1 preempts strategic rotation;
    # 2 = cron tick spawns; 3..10 share the 1/N strategic rotation. See
    # the closed todo-tree-plan spec for the spawn-default table.
    prio: int | None = None
    # Migration 0099 / alert dedup+lifecycle columns, promoted off jsonb
    # `meta` so the ``kind='alert'`` open-uniqueness index
    # (``uq_alert_open_source_fingerprint``) and the per-sighting dedup
    # UPDATE no longer touch an indexed jsonb column (HOT-update fix).
    # NULL for every non-alert ref.
    alert_source: str | None = None
    fingerprint: str | None = None
    resolved_at: datetime | None = None
    # Migration 0132 / DOI-completeness check. ``doi_status`` is
    # ``'valid'`` / ``'not_found'`` once checked, ``None`` before the
    # first check (mirrors ``retraction_status``'s vocabulary shape).
    # ``doi_validated_at`` is the check timestamp; ``None`` means
    # "never validated" — a first-class state distinct from "validated
    # and clean", never rounded down (see ``ingest/provenance.py``'s
    # ``check_ref_doi_validity``, the DOI twin of ``check_ref_retraction``).
    doi_status: str | None = None
    doi_validated_at: datetime | None = None
    # Migration 0164 / per-record ownership. FK to web_users.login. NULL
    # (the default, and every kind but the per-user ones) means unowned.
    # First consumer: kind='anki' — each card belongs to the AnkiWeb
    # account it syncs to.
    owner_login: str | None = None

    @property
    def is_one_page_pdf(self) -> bool:
        """True when ``pdf_pages`` spans exactly one page - the shape of an
        entitlement-preview PDF (docs/runbooks/elsevier-preview-pdf-
        remediation.md). The single definition read surfaces and evidence
        attach share. A lower bound of 0 is Marker's "no page number"
        sentinel, not a real first page (gr510135); a ref with no
        recorded span is not flagged."""
        m = _INT4RANGE_RE.fullmatch((self.pdf_pages or "").strip())
        return (
            m is not None
            and int(m.group(1)) >= 1
            and int(m.group(2)) - int(m.group(1)) == 1
        )

    @property
    def public_id(self) -> str:
        """Agent-facing identifier: slug for slug kinds, str(id) for numeric."""
        return self.slug if self.slug is not None else str(self.id)


@dataclass(frozen=True, slots=True)
class ResolvedHandle:
    """Result of resolving a universal handle to a ref.

    ``public_id`` is the id the per-kind handler already understands
    (slug for slug kinds, ``str(ref_id)`` for numeric), so the runtime
    can translate a handle to ``(kind, id)`` with zero handler changes.
    For a chunk handle, ``chunk_id`` is set and ``chunk_ord`` carries the
    chunk's ordinal (== ``ChunkRow.ord``), so the surface can build the
    per-kind selector ``public_id~chunk_ord``.
    """

    ref_id: int
    kind: str
    public_id: str
    chunk_id: int | None = None
    chunk_ord: int | None = None
    #: Set when the requested handle pointed at a ref that was merged /
    #: superseded (``meta.superseded_by``) and we transparently followed
    #: the tombstone to this live survivor. Carries the *original* handle
    #: string so the caller can emit a "please use the new handle" hint.
    redirected_from: str | None = None
    #: For a supplementary-information paper ref (``pdf_role='supplement'`` with
    #: an SI edge to a parent): the PARENT's slug. Citations point at the
    #: parent, so cite-producing callers (export, bibliography) use
    #: ``cite_public_id or public_id``; address-producing callers (``get``,
    #: link targets) keep using ``public_id``/``ref_id`` — they must reach the
    #: SI ref itself. ``None`` for every ordinary ref.
    cite_public_id: str | None = None


@dataclass(frozen=True, slots=True)
class ChunkRow:
    """A chunk row from the `chunks` table."""

    id: int
    ref_id: int
    ord: int  # 0-based, renumberable
    slug: str | None  # stable citation handle
    text: str
    token_count: int | None
    embedding: list[float] | None  # populated only when fetched explicitly
    density: Density | None
    meta: dict[str, Any]
    created_at: datetime
    updated_at: datetime
    # F19a + F20: extras appended at the end so existing tuple-indexed
    # callsites stay unaffected. Optional with sensible defaults so test
    # fixtures that construct ChunkRows by hand don't all need updates.
    chunk_kind: str = "paragraph"
    keywords: list[str] | None = None  # NULL until the chunk_keywords worker runs


@dataclass(frozen=True, slots=True)
class Link:
    """A link row from the `links` table."""

    id: int
    src_ref_id: int
    src_ord: int | None
    dst_ref_id: int
    dst_ord: int | None
    relation: Relation
    set_by: ActorSlug
    meta: dict[str, Any]
    created_at: datetime
    #: Raw chunk-id endpoints (``None`` for a ref-level edge). ``src_ord`` /
    #: ``dst_ord`` above carry the *ord* (a per-ref position); these carry the
    #: identity that maps into the reading-order tree — the address the
    #: link-rollup overlay (source-backfill 8a) walks up to a visible ancestor.
    src_chunk_id: int | None = None
    dst_chunk_id: int | None = None


@dataclass(frozen=True, slots=True)
class EdgeProposal:
    """The proposal receipt a writer-door link call returns when a machine
    structural edge is filed to the garden ledger instead of written
    (:meth:`LinksMixin.add_link_or_propose`, gr723211). ``review_id`` is the
    pending ``reviews`` row the garden consumer's judge decides; ``filed``
    is False when an identical proposal was already pending, so the call
    deduped onto it rather than writing a second row."""

    review_id: int
    src_ref_id: int
    dst_ref_id: int
    relation: str
    filed: bool = True


@dataclass(frozen=True, slots=True)
class RelationConstraint:
    """One ``relations`` row's constraint columns (migration 0180), as read by
    :meth:`Store.relation_constraints`. ``None`` kinds = unconstrained."""

    slug: str
    inverse_slug: str | None
    description: str
    domain_kinds: frozenset[str] | None = None
    range_kinds: frozenset[str] | None = None
    functional: bool = False
    transitive: bool = False
    acyclic: bool = False

    @property
    def constrained(self) -> bool:
        """True when the validator has anything to check for this relation
        (``transitive`` alone is a declaration, not a check)."""
        return bool(
            self.domain_kinds is not None
            or self.range_kinds is not None
            or self.functional
            or self.acyclic
        )


@dataclass(frozen=True, slots=True)
class S2Neighbor:
    """A row from ``s2_neighbors`` — one Semantic Scholar bibliography /
    cited-by neighbour of a held paper (migration 0106, the Sources/Cited
    tabs' feed). ``held_ref_id`` is ``None`` when the neighbour isn't (yet)
    held in the corpus; ``ord`` is the neighbour's position in the S2 list
    the fetch returned."""

    ref_id: int
    direction: S2Direction
    ord: int
    s2_id: str | None
    doi: str | None
    title: str | None
    year: int | None
    held_ref_id: int | None
    fetched_at: datetime


@dataclass(frozen=True, slots=True)
class BibEntry:
    """A row from ``paper_bib_entries`` (migration 0108, citation-bib-parse)
    — one parsed bibliography marker of a held paper's own reference list.
    ``marker`` is the numeric bracket citation number (``[126]``);
    ``doi``/``s2_id``/``held_ref_id`` are ``None`` until the ``bib_parse``
    worker's identity matcher resolves them (``held_ref_id`` only ever set
    once ``doi`` is). The Sources tab (citation-sources-tab) joins these
    onto ``s2_neighbors`` rows to replace the positional badge with the
    real bibliography marker; ``raw_text`` is the verbatim line, shown as
    the display line for an entry S2 doesn't carry."""

    ref_id: int
    marker: int
    raw_text: str
    authors: str | None
    journal: str | None
    year: int | None
    volume: str | None
    first_page: str | None
    doi: str | None
    s2_id: str | None
    held_ref_id: int | None


@dataclass(frozen=True, slots=True)
class Tag:
    """Unified tag representation across the tag namespaces.

    ``namespace`` is the tag *kind* — ``'closed'``, ``'flag'`` or
    ``'open'`` — not the closed-tag axis. For a closed tag the axis
    (``STATUS``, ``PRIO``, …) lives in :attr:`prefix`. This does not
    match the ``tags.namespace`` column: there the axis is the value
    for closed tags while flag/open rows take the ``'FLAG'`` / ``'OPEN'``
    sentinels (see the ``_tags_ops`` namespace-convention docstring).
    So ``t.namespace == 'STATUS'`` never matches — filter closed axes
    on ``t.prefix`` and use ``namespace`` only to separate the
    closed/flag/open piles (gr513890).
    """

    namespace: Namespace
    prefix: str | None  # closed only; None for flag/open — carries the axis
    value: str  # closed value, flag name, or open value

    @classmethod
    def closed(cls, prefix: str, value: str) -> Tag:
        return cls(namespace="closed", prefix=prefix, value=value)

    @classmethod
    def flag(cls, name: str) -> Tag:
        return cls(namespace="flag", prefix=None, value=name)

    @classmethod
    def open(cls, value: str) -> Tag:
        return cls(namespace="open", prefix=None, value=value.lower())

    @classmethod
    def parse(cls, s: str, *, known_flags: frozenset[str] | None = None) -> Tag:
        """Parse 'STATUS:done' / 'pinned' / 'nitrate-reduction' into a Tag.

        Disambiguation:
          * contains ':' AND prefix is all-uppercase  -> closed
          * matches a known flag name                 -> flag
          * else                                      -> open (lowercased)

        Permissive: accepts unknown closed values and any bare flag.
        Use :meth:`parse_strict` to reject inputs that violate the
        documented vocabulary discipline.
        """
        if ":" in s:
            prefix, _, value = s.partition(":")
            if prefix and prefix.isupper():
                return cls.closed(prefix, value)
        if known_flags and s in known_flags:
            return cls.flag(s)
        return cls.open(s)

    @classmethod
    def parse_strict(
        cls, s: str, *, kind: str | None = None, _allow_legacy_flag: bool = False
    ) -> Tag:
        """Parse + validate against the documented tag vocabulary.

        Raises ``BadInput`` for:
          * unknown values inside a registered closed prefix
            (e.g. ``STATUS:bogus`` when STATUS is restricted to
            ``open|doing|blocked|done|won't-do``)
          * bare flags that collide with a closed-vocab value
            (e.g. ``'urgent'`` must be written as ``'PRIO:urgent'``) —
            except when ``kind`` is listed in ``_KIND_ALLOWED_AXES``
            and exactly one usable, non-machinery axis carries the
            value: then the flag canonicalises to that closed
            spelling (``'speculative'`` on ``memory`` parses to
            ``DREAM:speculative``, gr802627). Several usable axes, a
            ``STATUS``/``PRIO``/``CACHE``/``WATCH`` winner, and
            unscoped or unrestricted-kind parses still refuse. An
            ``OPEN:``-prefixed spelling always resolves to the stored
            open tag it names — it never canonicalises (gr802627
            review).
          * closed-axis tags on kinds that don't use that axis
            (e.g. ``STATUS:`` on a ``memory`` — memories have no
            workflow state; see ``_KIND_ALLOWED_AXES``)

        If ``kind`` is provided and the kind has a restricted axis
        set, closed-prefix tags outside that set are rejected with
        an error that names the kind's allowed axes. Passing
        ``kind=None`` keeps the previous global-vocabulary behaviour
        for callers that don't know their kind at validation time
        (filter queries, migrations).

        The MCP critic flagged that the runtime previously accepted
        both shapes silently, leaving non-canonical tags that no
        filter query could find.
        """
        if not isinstance(s, str) or not s.strip():
            raise BadInput(
                f"invalid tag: {s!r}",
                next="tags must be non-empty strings (e.g. 'STATUS:done')",
            )
        # ``OPEN`` is the internal DB namespace sentinel for free-form
        # tags — never a real closed-vocab axis (see ``_CLOSED_VOCAB``,
        # which never registers it). Several displays (nursery digest,
        # draft "Work in progress" hints, the DB namespace column) render
        # an open tag with its literal storage prefix, e.g.
        # ``OPEN:child-failed:5``, even though the wire form never
        # carries it. Copy-pasting that displayed form into
        # ``tag(remove=[...])`` used to misparse as an unregistered
        # closed axis ("unknown closed-prefix axis: 'OPEN'") — strip the
        # sentinel and reparse the remainder as the open tag it actually
        # names (gr192827 item 10a). A bare remainder skips the
        # closed-collision machinery below entirely (gr802627 review):
        # ``OPEN:`` explicitly names the stored open row, so
        # ``OPEN:unknown`` resolves to the open tag even where the bare
        # flag would canonicalise to ``MOVE:unknown`` — without this the
        # displayed spelling couldn't reach pre-change rows either.
        explicit_open = s.startswith("OPEN:") and len(s) > len("OPEN:")
        if explicit_open:
            s = s[len("OPEN:") :]
        # Hard length cap. Tags are short structured labels that the
        # `tags` table indexes — a 600-char "ask-user:<paragraph of
        # analysis>" value bloats the index, breaks attention-view
        # rendering, and rotted state in production (June 2026). Above
        # this cap, write a chunk under the ref via
        # put(kind='memory', text='<long context>', link='todo:N',
        # rel='note-for') and tag with just the bare handle. The
        # TodoHandler.tag auto-redirect path catches the common
        # ask-user:/halt: offenders before this hard cap fires.
        if len(s) > 200:
            raise BadInput(
                f"tag value too long ({len(s)} chars, max 200); for longer "
                "messages, write a chunk and tag with a short handle",
                next=(
                    'create {"path": "memory/put", "text": "<long context>", "link": "todo:N", "rel": "note-for"}'
                    ' then create {"path": "todo/tag", "id": "<N>", '
                    '"add": ["ask-user:<short>"]}'
                ),
            )
        # Shape guard: a tag is a single space-free structured label. Any
        # whitespace — space, tab, newline, or carriage return — means the
        # value is prose, not a tag. The failure mode (gripe #39254, July
        # 2026) was an agent's ``claude -p`` yield narrative
        # ("ask-user:file writes disabled in sandbox …", single-line,
        # 120–200 chars) mis-yielded as an ``ask-user:`` value and
        # persisted verbatim as a tag. The 200-char cap above doesn't catch
        # a sub-200-char paragraph, and the first-pass newline-only guard
        # missed the single-line prose that is the real prod shape. Reto's
        # rule: tags carry no whitespace at all. The ``ask-user:`` /
        # ``halt:`` yield redirect (``handlers._tag_redirect``) runs on
        # *every* tag write path *before* this guard, rewriting a
        # legitimate whitespace/long yield to a short space-free
        # ``ask-user:see-chunk-N`` handle — so only a genuinely-malformed
        # (non-yield) whitespace tag reaches here, and legitimate labels
        # (``STATUS:open``, ``project:<slug>``) are untouched.
        if any(ch.isspace() for ch in s):
            # Name the label the caller almost meant: fold every
            # non-label run to '-' and lowercase (open tags normalise
            # lowercase anyway). A Slack-mention value like
            # ``user:Reto Stamm (<@UP4JTH873>, human)`` — pasted whole as
            # a tag (gr518632/gr518633) — yields a copyable
            # ``user:reto-stamm-up4jth873-human`` instead of a template
            # the agent must edit. The slug only ever shrinks the
            # <=200-char input, so it stays under the length cap above
            # and carries neither whitespace nor the ``<…>`` placeholder
            # brackets the next guard rejects.
            slug = re.sub(r"[^A-Za-z0-9:_-]+", "-", s).strip("-:_").lower()
            user_calls = ""
            if s.startswith("user:") and kind in (None, "memory"):
                user_calls = (
                    f"{render_verb('search', 'memory', tags=[slug])} or "
                    f"{render_verb('put', 'memory', text='<memory text>', tags=[slug])}; "
                    "keep the display name in text=, not the user: tag; "
                )
            raise BadInput(
                "tag value must not contain whitespace (no spaces, tabs, or "
                "newlines); whitespace means the value is prose, not a tag "
                "label",
                next=(
                    (
                        f"if it is a label: retry with the slugified form '{slug}'; "
                        if slug
                        else "if it is a label: hyphenate it into one "
                        "space-free token (e.g. 'topic:co2-capture'); "
                    )
                    + user_calls
                    + "if it is prose: pass it as text= (put) or q= "
                    "(search), not tags= — a tag takes a single "
                    "space-free label"
                ),
            )
        # Unsubstituted hint placeholder guard. `Next:` trailers advertise
        # templates like `add=['claimed-by:<self>']` for values the hint
        # renderer can't know (the caller's own agent name) — copying one
        # verbatim, angle brackets and all, used to pass every check above
        # and persist as a garbage tag value (e.g. a bogus claim owner the
        # nursery's stale-claim detector then reads). No real tag grammar
        # in this codebase ever uses ``<``/``>`` — every occurrence in a
        # hint or skill doc is a "replace this" template — so reject here,
        # at the single write choke point every handler's ``tag``/``put``
        # path funnels through (this guard never runs on a read: persisted
        # tags come straight off the ``tags`` table, not back through
        # ``parse_strict``).
        if "<" in s or ">" in s:
            raise BadInput(
                f"tag value {s!r} looks like an unsubstituted placeholder "
                "— replace <...> with a real value",
                next="e.g. add=['claimed-by:your-agent-name'], not add=['claimed-by:<self>']",
            )

        if explicit_open:
            # ``OPEN:`` names the stored open row verbatim — the
            # remainder resolves to the open tag it names, never a
            # closed axis and never the collision machinery below
            # (gr802627 review): ``OPEN:SPACE:personal`` is the open
            # tag ``space:personal``, not the closed ``SPACE:`` row,
            # and ``OPEN:unknown`` is the only spelling that reaches a
            # legacy ``(OPEN, 'unknown')`` row now that the bare flag
            # canonicalises to ``MOVE:unknown``.
            return cls.open(s)

        if ":" in s:
            prefix, _, value = s.partition(":")
            if prefix and prefix.isupper():
                allowed = _CLOSED_VOCAB.get(prefix)
                # The MCP critic (Apr 2026) flagged that ``DENSITY:sparse``
                # and ``CONFIDENCE:moderate`` were accepted at runtime
                # despite ``precis-tags`` documenting them as rejected.
                # Cause: this branch only validated values inside
                # *registered* prefixes; an unregistered uppercase
                # prefix passed straight through. Tighten: any
                # uppercase prefix that isn't in ``_CLOSED_VOCAB`` is
                # an unknown axis, not an open tag — reject with the
                # full registered list as the recovery hint. This
                # also catches typos like ``STATSU:open`` that would
                # otherwise survive into queries silently.
                if allowed is None:
                    if prefix in DECLARED_AXES:
                        # Declared machine/bookkeeping axis (pass markers,
                        # orphaned vocabularies): registered so filtering
                        # on it isn't refused; values are dynamic, so only
                        # the axis name is protected (slice 0d).
                        return cls.closed(prefix, value)
                    # Canonical-form hint matters: ``precis-tags``
                    # documents lowercase open tags as
                    # ``prefix:value`` (e.g. ``topic:co2-capture``),
                    # not ``prefix-value``. The MCP critic flagged
                    # the previous hint (``density-'bogus'``) as
                    # contradicting the docs and producing parse
                    # errors when copy-pasted. Spell the canonical
                    # ``lowercase:value`` form. (Critic MINOR #8.)
                    raise BadInput(
                        f"unknown closed-prefix axis: {prefix!r}:",
                        options=sorted(_CLOSED_VOCAB.keys() | DECLARED_AXES),
                        next=(
                            f"either use a registered axis "
                            f"({sorted(_CLOSED_VOCAB.keys() | DECLARED_AXES)}) or write "
                            f"this as a lowercase open tag "
                            f"(e.g. tags=['{prefix.lower()}:{value}'])"
                        ),
                    )
                # Per-kind axis enforcement runs *before* the value
                # check, because the kind-axis verdict is unconditional
                # (``STATUS:`` is wrong on ``memory`` regardless of the
                # value) and supersedes the value vocabulary. Doing
                # value-then-axis cost a wasted round-trip on the
                # broad usability pass 2026-05-30 (#3): an agent told
                # ``invalid STATUS value: 'foo' — options: open, doing,
                # …`` would retry with ``STATUS:open`` and *then* hit
                # the axis-not-allowed error, having burned a call. The
                # MCP critic earlier noted that ``STATUS:open`` on a
                # ``memory`` is a smell — memories have no workflow
                # state, so the tag is decorative at best and
                # misleading at worst (a filter query for open todos
                # shouldn't return memory rows). When ``kind=`` is
                # provided and the kind is in ``_KIND_ALLOWED_AXES``,
                # we require the closed prefix to be in that kind's
                # allowed axis set. Kinds not in the map are
                # unrestricted (backwards-compatible).
                if kind is not None:
                    kind_allowed = _KIND_ALLOWED_AXES.get(kind)
                    if kind_allowed is not None and prefix not in kind_allowed:
                        raise BadInput(
                            f"{prefix!r}: axis not allowed on kind {kind!r}",
                            options=sorted(kind_allowed),
                            next=(
                                f"kind={kind!r} accepts closed axes "
                                f"{sorted(kind_allowed)} - for {prefix.lower()} "
                                f"semantics write this as a lowercase open tag "
                                f"(e.g. tags=['{prefix.lower()}:{value}'])"
                            ),
                        )
                kind_values = (
                    _KIND_STATUS_VALUES.get(kind) if kind is not None else None
                )
                if prefix == "STATUS" and kind_values is not None:
                    if value not in kind_values:
                        raise BadInput(
                            f"invalid STATUS value for kind {kind!r}: {value!r}",
                            options=sorted(kind_values),
                            next=(
                                f"kind={kind!r} STATUS must be one of "
                                f"{sorted(kind_values)} — one value per "
                                "tag; for a cross-status read use "
                                f"{render_verb('search', kind, status='*')}"
                            ),
                        )
                    # The kind's own subset is authoritative — a value
                    # scoped to one kind (``staged`` is finding-only)
                    # deliberately stays out of the shared union, so an
                    # in-subset value returns here, before the union
                    # check below.
                    return cls.closed(prefix, value)
                if prefix == "PRIO":
                    numeric = re.fullmatch(r"[0-9]+", value)
                    if numeric is not None and 1 <= int(value) <= 10:
                        # The tag form carries the column number
                        # (gr592664: one axis, two spellings) —
                        # ``PRIO:3`` parses as the prio=3 spelling;
                        # ``PRIO:03`` canonicalises to ``PRIO:3``. On
                        # the workflow kinds the handler translates it
                        # into ``refs.prio`` and strips the tag
                        # (``_prio_tag.split_prio``), same as the names.
                        return cls.closed(prefix, str(int(value)))
                    if numeric is not None or re.fullmatch(r"[pP][0-9]+", value):
                        # Out of the 1..10 range or p-prefixed:
                        # ``PRIO:0`` / ``PRIO:11`` name no column value
                        # and ``PRIO:p3`` reads as the P0..P4 scale —
                        # still no single reading, so refuse with the
                        # real spellings.
                        raise BadInput(
                            f"invalid PRIO value: {value!r} — PRIO: takes a "
                            "name or a number 1..10",
                            options=sorted(allowed),
                            next=(
                                f"write PRIO:{{{'|'.join(sorted(allowed))}}} or "
                                "PRIO:<1..10> (1 = hottest, 5 = default); "
                                "prio=<1..10> on put/tag is the same axis"
                            ),
                        )
                if value not in allowed:
                    # A STATUS value scoped to one kind (finding's
                    # ``staged``) is not in the union but is a valid
                    # unscoped spelling — kind=None parses serve
                    # cross-kind filters. Concrete kinds still refuse
                    # it (their subset check above, or this union check
                    # when they are unrestricted).
                    if (
                        prefix == "STATUS"
                        and kind is None
                        and value in _STATUS_VALUES_ANY_KIND
                    ):
                        return cls.closed(prefix, value)
                    close = difflib.get_close_matches(
                        value, sorted(allowed), n=3, cutoff=0.6
                    )
                    hint = f" — close matches: {', '.join(close)}" if close else ""
                    raise BadInput(
                        f"invalid {prefix} value: {value!r}{hint}",
                        options=sorted(allowed),
                        next=(f"{prefix}: must be one of {sorted(allowed)}"),
                    )
                return cls.closed(prefix, value)

        # Bare-flag form. Reject if it collides with a registered
        # closed-vocab value whose axis is actually usable on this
        # kind — agents that wrote `'urgent'` instead of
        # `'PRIO:urgent'` on a kind that accepts ``PRIO:`` would
        # otherwise produce an open-tag row that never matches
        # ``tags=['PRIO:urgent']`` filter queries.
        #
        # **Kind-scoped collision check.** Round-2 picky N1, 2026-05-30:
        # before the scoping, ``tags=['pinned']`` on ``kind='memory'``
        # was rejected because ``pinned`` is a value under ``CACHE:`` —
        # even though ``memory`` doesn't allow the ``CACHE:`` axis at
        # all. The skill index actually *teaches*
        # ``tag(kind='memory', add=['pinned'])`` as a canonical
        # example, so the collision check was rejecting documented
        # usage. The fix: a bare flag is rejected only when the kind
        # is one that allows the colliding closed axis. Cross-kind
        # callers (no ``kind=``) keep the strict-rejection behaviour
        # so the type-error surface stays unambiguous for unscoped
        # writes.
        # The collision set (:func:`_flag_collisions`) is *every* axis
        # carrying the value usable on this kind, not the single
        # ``_RESERVED_FLAGS`` winner — that map keeps only its last
        # write per value, so a multi-axis value (``unknown`` spans
        # ten) let an axis the kind can't carry mask a real collision
        # on one it can: ``TRANSPORT:unknown`` hid ``MOVE:unknown`` on
        # ``memory`` and the flag stayed open (gr802627 review).
        # An ``OPEN:``-prefixed input never reaches here — it resolved
        # to the stored open row it names above.
        usable = _flag_collisions(s, kind)
        if not usable:
            # No collision at all, or none of the colliding axes is
            # usable on this kind — no future ``tags=[AXIS:s]`` filter
            # could ever match here, so the bare flag does not
            # actually shadow a closed form. Accept as an open tag.
            return cls.parse(s)
        if len(usable) > 1:
            if _allow_legacy_flag:
                return cls.parse(s)
            on_kind = f" on kind {kind!r}" if kind is not None else ""
            raise BadInput(
                f"bare flag {s!r} is ambiguous{on_kind} — "
                "it collides with several closed values",
                options=[f"{p}:{s}" for p in usable],
                next=f"spell the axis, e.g. tags=['{usable[0]}:{s}']",
            )
        canonical = f"{usable[0]}:{s}"
        # Canonicalise over bounce (gr802627): when the kind's
        # allowed axes pin the flag to exactly one plain tag
        # reading — ``speculative`` on ``memory`` can only be
        # ``DREAM:speculative``, ``personal`` only
        # ``SPACE:personal`` — the rejection's recovery was
        # always that same rewrite, so emit it directly and
        # spare the round-trip. The rewrite stays off for:
        #   * unscoped parses and kinds absent from
        #     ``_KIND_ALLOWED_AXES`` — every registered axis is a
        #     candidate, so the single-axis collision still
        #     refuses (the kind might restrict the axis away);
        #   * ``STATUS``/``PRIO``/``CACHE``/``WATCH``
        #     (``_FLAG_NO_REWRITE_AXES``) — their spellings
        #     route through lifecycle, prio-column and
        #     re-fetch machinery that reads the raw tag list
        #     or renders state from elsewhere (``split_prio``,
        #     gripe's resolved-comment and claim guards, the
        #     watch sweep); a silently-minted tag row would
        #     bypass or fake all of it.
        if (
            kind is not None
            and kind in _KIND_ALLOWED_AXES
            and usable[0] not in _FLAG_NO_REWRITE_AXES
        ):
            # Re-parse the closed spelling so per-kind value
            # rules still gate the rewrite; a value the kind
            # can't carry falls back to the strict rejection.
            try:
                return cls.parse_strict(canonical, kind=kind)
            except BadInput:
                pass
        if _allow_legacy_flag:
            return cls.parse(s)
        raise BadInput(
            f"bare flag {s!r} collides with closed value {canonical!r}",
            next=f"use tags=[{canonical!r}] instead of tags=[{s!r}]",
        )

    @classmethod
    def normalize_filter(
        cls,
        tags: list[str] | None,
        *,
        kind: str | None = None,
        axis_in_use: Callable[[str], bool] | None = None,
        legacy_source_tags: bool = False,
    ) -> list[str] | None:
        """Validate and canonicalise a tag-filter list at the agent boundary.

        Used by handler ``search`` (and any future ``list``) methods
        that accept a ``tags=`` kwarg. Each tag is run through
        :meth:`parse_strict` (so bad input raises the same
        ``BadInput`` shape as ``put``), then converted back to its
        canonical string form via ``__str__`` for the SQL layer.

        A leading ``!`` negates the entry (gr568354): ``'!card:x'``
        excludes refs carrying ``card:x`` and composes with the
        positive entries (AND) and ``q=``. The ``!`` is re-emitted on
        the canonical string — ``'!STATUS:open'`` — so downstream
        consumers split polarity without re-parsing; a bare ``'!'`` or
        ``'!!x'`` raises ``BadInput``.

        A bare flag that canonicalises to a closed spelling is emitted
        with a ``~`` marker (``'~MOVE:unknown'``, gr802627 review): the
        flag names the *token*, so the filter reaches every stored
        shape — the closed row AND ``OPEN``/``FLAG`` rows written
        before the flag had a closed home. ``~`` is emission-only
        syntax for :func:`build_tag_filter`'s expansion, never a
        caller spelling; an explicit ``OPEN:x`` input names the stored
        open row *only* — emitted as the ``=OPEN:x`` exact-axis escape
        so the filter stays off ``FLAG`` rows carrying the same value.

        ``kind=`` is forwarded to ``parse_strict`` for per-kind axis
        enforcement. Callers that filter across kinds should pass
        ``kind=None`` to keep the global vocabulary.

        ``axis_in_use`` (gr504808): predicate answering "is this
        UPPERCASE namespace present in the tags table?". The corpus
        carries dozens of machine-stamped axes the ``_CLOSED_VOCAB``
        registry never lists (``MATERIAL:``, ``METHOD:``, … — facets
        already render them); a *read* filter naming one of those must
        pass, while a truly unknown axis still refuses with the
        registered list. Writes stay strict — ``axis_in_use`` is a
        filter-only escape, never applied by ``parse_strict`` itself.

        Paper access markers also pass through on reads. The store
        evaluates them against metadata and identifiers.

        Sorted and dated source reads set ``legacy_source_tags`` to keep
        existing exact namespace filters and match OPEN/FLAG rows when a
        bare flag collides and cannot canonicalise to one closed spelling.

        Returns ``None`` for ``None`` or empty input so callers can
        forward to the store's ``tags=`` kwarg unchanged — the
        downstream :func:`build_tag_filter` treats ``None``/``[]`` as
        a no-op.
        """
        if not tags:
            return None
        # gr492995: ``tags=['DREAM:speculative', 'speculative']`` — the bare
        # flag restates a closed value already in the filter; drop it
        # instead of rejecting the call. The dedup reads the same
        # collision set parsing does (:func:`_flag_collisions`, gr802627
        # review): a bare flag drops only when the kind pins it to one
        # closed spelling that is already given — the last-wins
        # ``_RESERVED_FLAGS`` map used to let ``TRANSPORT:unknown``
        # swallow the genuinely ambiguous ``unknown``.
        given = {t.strip() for t in tags}

        def _restates_closed(t: str) -> bool:
            s = t.strip()
            if ":" in s:
                return False
            usable = _flag_collisions(s, kind)
            if len(usable) != 1 or f"{usable[0]}:{s}" not in given:
                return False
            if legacy_source_tags:
                # Source mode keeps an unrewritten flag as its own
                # predicate (gr802627 review, td802978): a flag the
                # kind won't canonicalise — a machinery axis like
                # STATUS, an unrestricted kind, an unscoped parse —
                # stays a literal OPEN/FLAG filter, a second predicate
                # the closed spelling never implied
                # (``tags=['STATUS:done', 'done']`` demanded both).
                # Only a flag the kind would rewrite — where the ``~``
                # expansion already reaches the closed row — is a
                # real restatement.
                return (
                    kind is not None
                    and kind in _KIND_ALLOWED_AXES
                    and usable[0] not in _FLAG_NO_REWRITE_AXES
                )
            return True

        tags = [t for t in tags if not _restates_closed(t)]
        out: list[str] = []
        for t in tags:
            s = t.strip()
            # gr568354: a leading ``!`` negates the tag — ``'!card:x'``
            # excludes refs carrying ``card:x`` and composes with the
            # positive entries (AND) and ``q=``. The ``!`` is filter
            # syntax only: it is re-emitted on the canonical string so
            # :func:`build_tag_filter` and the Python post-filters can
            # split polarity without re-parsing.
            negated = s.startswith("!")
            if negated:
                body = s[1:]
                if not body.strip() or body.lstrip().startswith("!"):
                    raise BadInput(
                        f"invalid tag filter {t!r} — '!' negates exactly one tag",
                        next=(
                            "tags=['!<tag>'] excludes refs carrying <tag> "
                            "(e.g. tags=['!card:experiment']); a bare '!' "
                            "filters nothing"
                        ),
                    )
            else:
                body = t
            # The axis-in-use probe reads the stripped spelling for a
            # negated entry (``s`` still carries the ``!``); positive
            # entries keep the historical ``s`` probe.
            probe = body.strip() if negated else s
            prefix, _, value = probe.partition(":")
            if probe in PAPER_ACCESS_FILTERS or (
                legacy_source_tags
                and prefix.startswith("=")
                and len(prefix) > 1
                and value
            ):
                out.append(f"!{probe}" if negated else probe)
                continue
            if (
                prefix
                and prefix.isupper()
                and value
                and prefix not in _CLOSED_VOCAB
                # ``OPEN:`` is the stored-open sentinel, not an axis
                # the fallback may consume — it routes through
                # :meth:`parse_strict` (which resolves the remainder to
                # the stored open row, lowercased) and emits the
                # ``=OPEN:`` escape below. Left to the fallback,
                # ``OPEN:SPACE:personal`` looked up the uppercase
                # remainder while writes store ``space:personal``
                # (gr802627 review — whenever the tag table holds the
                # ``OPEN`` namespace, which is always).
                and prefix != "OPEN"
                and axis_in_use is not None
                and axis_in_use(prefix)
            ):
                # In-use but unregistered axis: pass the canonical
                # ``PREFIX:value`` form through verbatim —
                # :func:`build_tag_filter` parses it identically.
                canon = f"{prefix}:{value}"
            else:
                parsed = cls.parse_strict(
                    body, kind=kind, _allow_legacy_flag=legacy_source_tags
                )
                canon = str(parsed)
                if parsed.namespace == "closed" and ":" not in body:
                    # A bare flag the kind pinned to one closed
                    # spelling — mark it ``~`` so the stored-shape
                    # expansion reaches the closed row AND legacy
                    # OPEN/FLAG rows with the same token (gr802627
                    # review). An explicit ``AXIS:v``/``OPEN:v``
                    # spelling stays single-shape.
                    canon = f"~{canon}"
                elif body.startswith("OPEN:"):
                    # An explicit ``OPEN:x`` names the stored open row
                    # *only* — the ``=OPEN:`` exact-axis escape keeps
                    # the filter off ``FLAG`` rows carrying the same
                    # value (gr802627 review).
                    canon = f"=OPEN:{parsed.value}"
                elif canon.startswith("~"):
                    # A stored open ``~foo`` row is only reachable via
                    # the ``=OPEN:`` exact-axis escape — a bare
                    # ``~foo`` now reads as the expansion marker.
                    canon = f"=OPEN:{canon}"
            out.append(f"!{canon}" if negated else canon)
        return out

    def __str__(self) -> str:
        if self.namespace == "closed":
            return f"{self.prefix}:{self.value}"
        return self.value


# ---------------------------------------------------------------------------
# Closed-prefix tag vocabularies
# ---------------------------------------------------------------------------
# Each registered prefix carries a closed set of allowed values. The
# runtime rejects unknown values via :meth:`Tag.parse_strict`. To add a
# new prefix, append here AND update the docs (`precis-tags`,
# `precis-todo-help`, etc.).
#
# STATUS values match TodoHandler's documented lifecycle. Everything
# else is provisional — best-effort coverage of vocabulary actually used
# in the codebase + skill docs.

# Per-kind subset of the unioned ``STATUS`` vocabulary below. ``STATUS``
# hosts several workflows (todo, gripe, finding, ...); a kind listed here
# only accepts its own values (``refuted`` is a finding status, not a
# gripe one). Kinds not listed accept the full union. Gripe is also
# enforced at commit by the 0176 deferred triggers — keep in sync. The
# ref_tags trigger fires on every kind's tag writes (a WHEN clause cannot
# see refs.kind): measured ~4 µs/row, i.e. a 100k-row insert 1.6 s → 2.2 s
# incl. commit. Revisit only if a bulk tag sweep shows it.
_KIND_STATUS_VALUES: dict[str, frozenset[str]] = {
    "gripe": frozenset(
        {
            "open",
            "triaged",
            # ``fixing`` (gr541800, migration 0267): a ``claimed-by:``
            # lease is held — written on claim, back to triaged on a
            # lease drop without a ``resolved:`` comment.
            "fixing",
            "ready_for_fix",
            "in_review",
            # The verify split (gr543584, migration 0268): ``auto_verify``
            # is checked by the deploy-time validator (sha in prod →
            # done); ``user_verify`` waits on a human check via one
            # ask-user todo per deploy. ``verify`` stays accepted as the
            # legacy spelling of ``auto_verify`` (0268-era rows).
            "verify",
            "auto_verify",
            "user_verify",
            # ``needs_spec`` (gr543698): triage parks an ill-specified
            # gripe until a docs/backlog spec names it (the deploy
            # verifier closes it then) or a human sends it back to
            # ``open``.
            "needs_spec",
            # ``parked`` (gr543711): waits on a wake condition in
            # ``meta.until``; the ``gripe_parked`` cadence returns it to
            # ``open`` when met. Non-terminal but off every open queue.
            "parked",
            # ``held`` (gr764123, migration 0368): the friction-gripe
            # holding lane — a friction filing sits held while the
            # ``gripe_triage`` sweep groups and dedups it; its group
            # releases to ``open`` on the third separate run in 30 days,
            # else ages out to ``wontfix``. Off every open queue like
            # ``parked``, but machine-managed — no ``meta.until``.
            "held",
            "done",
            "wontfix",
        }
    ),
    # Todo lifecycle (migration 0013): ``paused`` parks a subtree,
    # ``auto-timeout`` is written by the auto-check worker. Terminals —
    # done / won't-do / auto-timeout — are shared with every "still
    # open" SQL predicate via ``precis.todo.TERMINAL_TODO_STATUSES``
    # (keep in sync). gr482126: ``abandoned``/``dormant``/``active`` are
    # quest vocabulary; accepting ``STATUS:abandoned`` on a todo left it
    # "open" to every terminal-status query (nursery long-wait, doctor,
    # hubs, quest search).
    "todo": frozenset(
        {
            "open",
            "doing",
            "blocked",
            "done",
            "won't-do",
            "paused",
            "auto-timeout",
        }
    ),
    # Quest perpetual lifecycle — a quest has no ``done`` (migration
    # 0065; also guarded in ``QuestHandler.tag`` via ``_LIFECYCLE``,
    # which reads this entry).
    "quest": frozenset({"active", "dormant", "abandoned"}),
    # Finding citation-chase lifecycle (chase worker transitions plus
    # ``canonical`` for the taproot claim hub — ``mint_hub`` is its sole
    # writer). ``staged`` is deliberately finding-only and NOT in the
    # shared union: a bare ``staged`` open tag stays legal on other
    # kinds, and kinds that accept the union (``plan``, ``markdown``, …)
    # still refuse ``STATUS:staged``.
    "finding": frozenset(
        {
            "staged",
            "tracing",
            "established",
            "multi_candidate",
            "dead_chain",
            "refuted",
            "acquiring",
            "canonical",
            # Legacy terminal value — prod findings carry it from the
            # pre-subset unrestricted era (gr520907); it must stay
            # addable/removable/searchable, no migration.
            "won't-do",
        }
    ),
    # Job lifecycle (executors/_common.py WAITING_* + claim/finish). The
    # tag verb only moves jobs along the agent-allowed edges in
    # ``JobHandler._AGENT_TRANSITIONS``; this set is the vocabulary.
    "job": frozenset(
        {
            "queued",
            "submitted",
            "running",
            "succeeded",
            "failed",
            "cancelled",
            "cancel_requested",
            "waiting_children",
            "waiting_time",
            "waiting_ask_user",
            "waiting_manual_kick",
            "yielded",
            # Memory-kill triage park (gr595538): a job killed for memory
            # twice, waiting on its ``memory_triage`` job's verdict — not
            # woken by any selector, terminal only via the triage's
            # disposition. Keep in sync with ``_common.PARKED``.
            "parked",
            # Terminal wall-deadline verdict (gr647914 / td648501):
            # ``ssh_node``'s deadline kill writes it only for a job_type
            # declaring ``deadline_kill_meta`` (``land_slice``), so the
            # card renders ``status: timed-out``; hyphenated is the
            # canonical spelling (``_common.TIMED_OUT``).
            "timed-out",
        }
    ),
}

#: Every STATUS value valid on *some* kind — a superset of the shared
#: union when a value is scoped to one kind (finding's ``staged``).
#: Unscoped parses (cross-kind tag filters run ``parse_strict`` with
#: ``kind=None``) accept these so ``search(status='staged')`` and
#: ``tags=['STATUS:staged']`` still work; a concrete ``kind=`` still
#: enforces its own subset or the union — writes always carry one.
_STATUS_VALUES_ANY_KIND: frozenset[str] = frozenset(
    {v for vals in _KIND_STATUS_VALUES.values() for v in vals}
)

_CLOSED_VOCAB: dict[str, frozenset[str]] = {
    # STATUS hosts two distinct workflows on the same axis:
    #
    # * todo / gripe — original lifecycle:
    #     open → doing → done (or blocked / won't-do)
    # * finding — the citation-chase lifecycle (chase worker):
    #     tracing → established (or multi_candidate / dead_chain)
    #     acquiring → tracing → ... (the acquisition-mode mint
    #     — a claim minted before its supporting paper is in the corpus;
    #     precedes tracing, never terminal on its own)
    #
    # Both are unioned here so filter-time validation
    # (``Tag.normalize_filter`` → ``parse_strict``) accepts either.
    # Kind-axis enforcement (``_KIND_ALLOWED_AXES``) decides which
    # kinds may carry STATUS at all; the value-subset that's
    # meaningful per kind is documented in each handler's skill.
    "STATUS": frozenset(
        {
            "open",
            "doing",
            "blocked",
            "done",
            "won't-do",
            "tracing",
            "established",
            "multi_candidate",
            "dead_chain",
            # Refuted lifecycle (me690849
            # §"Refuted lifecycle"). Terminal, no transition machinery —
            # applied via the existing tag verb, not the chase worker. A
            # rejected hypothesis finding gets `retracts`/`superseded-by`
            # linked to the negative-ruling finding, which is stamped
            # `STATUS:refuted`. This is the do-not-repropose ledger:
            # default-excluded from search (`store/_tag_filter.py`
            # `refuted_fence`), reachable via `status='refuted'`.
            "refuted",
            # Acquisition-mode findings — a
            # claim minted via wants=/provenance= before its supporting
            # paper is in the corpus. Precedes `tracing`; the chase worker
            # polls the linked `awaits-evidence` stub(s) and flips this to
            # `tracing` once one is grounded, or to `dead_chain` on honest
            # give-up (all stubs exhausted past the grace window).
            "acquiring",
            # taproot claim hub (hub.py::mint_hub) — a canonicalized claim
            # node, off the chase-status lifecycle (never `tracing` /
            # `established`).
            "canonical",
            # gripe lifecycle (migration 0005 / handler rewrite).
            # ``open`` is shared with todo above; the rest are the
            # gripe lifecycle (accepted on gripe and on kinds that
            # take the full union — todo/job/quest carry their own
            # subsets).
            "triaged",
            # ``fixing`` (gr541800, migration 0267): claimed, in build.
            "fixing",
            "ready_for_fix",
            "in_review",
            # ``verify`` (pipeline v2, migration 0247): fix deployed,
            # awaiting the probe verdict — non-terminal, sits between
            # ``in_review`` and ``done``. gr541800 widens it: on main
            # with the sha in a ``resolved:`` comment, awaiting the gated
            # release that ``scripts/gripe-validate`` flips to done.
            "verify",
            "wontfix",
            # job lifecycle (migration 0005 / fix_gripe substrate).
            # ``submitted`` is reserved for future cluster
            # executors (slurm); ``claude_inproc`` jobs go
            # queued → running → succeeded|failed|cancelled.
            "queued",
            "submitted",
            "running",
            "succeeded",
            "failed",
            "cancelled",
            "cancel_requested",
            # todo-tree (migration 0013 / Slice 1). ``paused`` pauses
            # a subtree — its leaves drop out of ``view='doable'`` until
            # the branch is unpaused (the doable filter walks the
            # ancestor chain). ``auto-timeout`` is written by the
            # auto-check worker (Slice 1b) when an auto_check leaf
            # exceeds its ``meta.auto_check.timeout_at`` without
            # resolving; the nursery sweep surfaces these for triage.
            "paused",
            "auto-timeout",
            # coordinator yield/resume (executors/_common.py). A
            # coordinator Yield parks the job at one of these until
            # the wake_runner re-queues it. They were used by the
            # executor but missing here, so ``_common.set_status``
            # (which validates via ``parse_strict``) raised BadInput
            # on the first real Yield — coordinator tests stubbed
            # ``_set_status`` and never hit it. Keep in sync with the
            # WAITING_* constants there.
            "waiting_children",
            "waiting_time",
            "waiting_ask_user",
            "waiting_manual_kick",
            # relax-slices: a checkpointed job that released its claim
            # past its slice budget. Claimable like ``queued`` — NOT a
            # waiting_* park (nothing wakes it; it competes in the
            # claim order) and not terminal.
            "yielded",
            # Memory-kill triage park (gr595538) — a twice-memory-killed
            # job waiting on its ``memory_triage`` verdict. Keep in sync
            # with ``_common.PARKED``.
            "parked",
            # Terminal wall-deadline verdict (gr647914 / td648501) —
            # the job axis's distinct timed-out status, written only by
            # ``ssh_node``'s deadline kill for a job_type declaring
            # ``deadline_kill_meta``. Keep in sync with
            # ``_common.TIMED_OUT``.
            "timed-out",
            # quest lifecycle (migration 0065 / ``quest-layer`` (git-only)).
            # A quest is a perpetual striving — it has NO `done`. `active` (we
            # strive) → `dormant` (set aside, may reawaken) → `abandoned`
            # (renounced). Only these three are meaningful on kind='quest'.
            "active",
            "dormant",
            "abandoned",
        }
    ),
    "PRIO": frozenset({"low", "normal", "high", "urgent"}),
    "SRC": frozenset({"primary", "secondary"}),
    "CACHE": frozenset({"fresh", "stale", "pinned"}),
    # ``WATCH:<interval>`` marks cache-backed refs that should be
    # auto-refreshed by the nightly maintenance driver. The cron
    # scans ``search(tags=['WATCH:daily'])`` and re-fetches each
    # match via ``get(..., mode='refresh')``. Closed vocabulary so
    # a typo (``WATCH:dialy``) fails loud at write time instead of
    # silently dropping the row from the sweep. (gripe:3681 phase 4.)
    "WATCH": frozenset({"hourly", "daily", "weekly", "monthly"}),
    # Dreaming provenance (gr690614). Agent-authored
    # rows carry a DREAM: axis so they're identifiable and fenceable:
    #   * ``DREAM:consolidated`` — a survivor minted by a ``supersede``
    #     merge (stays visible in default search).
    #   * ``DREAM:speculative`` — a low-confidence inspiration note
    #     (hidden from default search; opt back in with an explicit
    #     ``tags=['DREAM:speculative']`` filter).
    #   * ``DREAM:acquire`` — a paper stub minted by the gated ``acquire``
    #     tool (a region kept citing a paper the corpus doesn't hold);
    #     the ``fetch_oa`` worker auto-claims it, else it waits on the
    #     ``precis stubs`` backlog. Lives on the ``paper`` axis.
    # Registered as a closed axis (not a free open tag) because the
    # tag parser routes every ``UPPERCASE:`` prefix to the closed
    # namespace, so an agent writing ``DREAM:speculative`` through the
    # validated tag/put verb needs the axis registered to pass
    # ``parse_strict``. Closed vocab also gives typo protection.
    "DREAM": frozenset({"consolidated", "speculative", "acquire"}),
    # Chunk-level information density (broad-pass usability finding #4).
    # Written by the chunk pipeline into ``chunk_tags`` (see
    # ``_chunks_ops.py`` — namespace='DENSITY' tags on chunks). Registered
    # here so the namespace is known to the validation layer — an agent
    # tagging a ref with ``DENSITY:dense`` now gets "axis 'DENSITY' not
    # allowed on kind X" (via ``_KIND_ALLOWED_AXES``) instead of the
    # misleading "unknown closed-prefix axis." DENSITY is not added to
    # any kind's allowed-axes list because density is a chunk property,
    # not a ref property — chunk-level inspection lives behind
    # ``get(kind='<file>', view='log')`` and per-chunk tag queries.
    "DENSITY": frozenset({"dense", "medium", "sparse"}),
    # Provenance axis for on-demand, externally-sourced corpora that
    # should be *namespaced out of default search* rather than mixed
    # into the curated library. ``ORIGIN:wikipedia`` is stamped on
    # every ``wikipedia`` ref at fetch time (see WikipediaHandler) and
    # fenced from default + cross-kind (``kind='*'``) search the same
    # way ``DREAM:speculative`` is — the fence lifts on an explicit
    # ``tags=['ORIGIN:wikipedia']`` filter or a ``kind='wikipedia'``
    # scope (see ``store/_tag_filter.wiki_fence``). Closed vocab so a
    # typo fails loud and so new on-demand sources (gutenberg, …) are
    # added here deliberately, not sprayed as free tags.
    "ORIGIN": frozenset({"wikipedia"}),
    # Manuscript-audit category (draft content-QA). A citation/preflight
    # audit anchors a change-request ``todo`` at the offending draft chunk
    # (``meta.anchor='dc<id>'``) and stamps an ``AUDIT:<category>`` tag so
    # the defect is a first-class, filterable axis — ``search(kind='todo',
    # tags=['AUDIT:missing-citation'])`` — and the draft reader can badge
    # the chunk by category. This is the substrate a content defect belongs
    # in (see ``precis-gripe-help`` "a gripe is a bug in precis, not a
    # defect in your content"); it is *not* a gripe. Closed vocab so a typo
    # fails loud and new categories are added here deliberately.
    "AUDIT": frozenset(
        {
            "missing-citation",
            "empty-stub",
            "unsupported-claim",
            "citation-drift",
            "missing-data",
            # Memory attribution gate (derived): a number written next to a
            # citation is not in the cited text. Set by MemoryHandler on
            # write and by scripts/memory-attribution-audit; cleared by a
            # clean rewrite. Agents may also set it by hand.
            "ungrounded-number",
            # Advisory memory write-shape checks, cleared by clean rewrites.
            "grab-bag",
            "unanchored-plan",
            "old-sha",
            "history-density",
            "missing-route",
            "title-shape",
            # Memory text breaks precis-notation-canon (UTF-8 units and
            # exponents, no TeX outside quotes or derivations). Detector
            # only; cleared by a clean rewrite, never auto-rewritten.
            "notation",
            # bib_parse detector (gr572843): the Crossref record an entry's
            # authors/year/pages resolved to carries a title that disagrees
            # with the title the entry prints — a bibliography line spliced
            # from two references. Stamped on the citing paper by the
            # worker; flags only, never rewrites the entry.
            "spliced-ref",
            # Spec-root placement (gr631564, dropped by gr631890): a spec
            # root (spec:<slug> + section:index) whose part-of chain never
            # reached the Specifications hub me568215 — e.g. hung off a
            # topical hub. The write-time audit and memory-lint check are
            # retired — listing by tag (search view='toc') makes placement
            # free, so nothing needs enforcing beyond tagging. The axis
            # value stays registered: rows stamped while the check ran
            # remain filterable history.
            "spec-root-parent",
            # Docs-currency audit (gr690436): the skill_audit worker pass
            # found a falsifiable claim in a shipped doc — a verb example
            # the dispatch gates refuse, a repo path/env var/handle that
            # no longer resolves. Stamped on the skill ref (and on the
            # fix:docs gripe the pass files) so
            # ``search(kind='skill', tag='AUDIT:stale')`` enumerates rotted docs.
            # Cleared by a clean re-audit, never auto-rewritten.
            "stale",
        }
    ),
    # Argument graph — retraction-ripple marker. Set by the
    # write-time link hook (`store._argument_ops`) when an inference is
    # reachable, via the kind-scoped `entailed-from`/`entails` walk, from a
    # premise citing a paper that carries an inbound `retracts` /
    # `raises-concern-about` edge. System-set (`_SYSTEM_WRITABLE_PREFIXES`
    # in `_mappers.py`, mirroring SRC/CACHE/DENSITY) — the agent-facing
    # `tag()` verb refuses author add/remove (MemoryHandler.tag). Derived,
    # not toggled: every retraction-edge add *or* remove recomputes and
    # sets/clears the flag to match current reachability. Advisory, never a
    # blocking STATUS: transition. No author-facing `TRUST:` axis in v1 —
    # trust is the absence of a concern edge (§4, R3).
    "STALE": frozenset({"retracted-premise"}),
    # Taproot Phase-2 predecessor (open #11, me694691).
    # A `finding`-ref discriminator written by
    # the `axis:taproot` classifier pass (data/axes/taproot.yaml): `TAPROOT:claim`
    # = a grounded world-claim (the taproot claim hub + evidence edges attach
    # only here), `TAPROOT:review` = an editorial/manuscript note (excluded from
    # the claim graph). Registered here — like DENSITY — so the validation
    # layer knows the namespace; unlike DENSITY it is a REF tag, so listing it
    # is load-bearing: `search(kind='finding', tags=['TAPROOT:claim'])` routes
    # through `parse_strict`, which rejects an unregistered UPPERCASE axis.
    # NOT added to `finding`'s allowed-axes because `finding` is deliberately
    # unlisted in `_KIND_ALLOWED_AXES` (unrestricted); listing it would strip
    # its other axes. `canon.block()` reads these via raw SQL.
    "TAPROOT": frozenset({"claim", "review"}),
    # Quest dossier attempt-tree ledger (dossier-hygiene design, quest package
    # docstring). A CHUNK tag on each ledger-node chunk (see
    # ``precis.quest.dossier``), one per strategic direction; ``open`` /
    # ``active`` / ``tried`` / ``ruled-out`` are ``dossier.py``'s
    # ``_STATUSES`` (the model-facing vocabulary — the value ``add_attempt``/
    # ``mark_attempt`` clamp bad input to); ``idea`` is registered here for a
    # noted-but-not-yet-pursued direction but not yet wired into that clamp.
    # Author-only (a model/tick writes it explicitly via
    # ``Tag.closed("ATTEMPT", ...)``, bypassing ``parse_strict`` — never
    # LLM-classified), so deliberately has NO ``data/axes/*.yaml`` — one would
    # wrongly register a phantom ``axis:attempt`` service in
    # ``/categorizers``.
    "ATTEMPT": frozenset({"open", "active", "tried", "ruled-out", "idea"}),
    # Memory space (me690866): which corpus a
    # node belongs to. ``research`` is the default stamp on a ``memory``
    # (``MemoryHandler.default_tags_on_create``); ``repo-dev`` marks the
    # dev-harness memory (``precis memory mirror import``); ``personal``
    # is registered so the axis is closed (pillar 4, nothing writes it).
    # Code-only like ATTEMPT — no ``data/axes/*.yaml``, no migration. Listed on
    # memory / skill / todo / gripe in ``_KIND_ALLOWED_AXES``; ``finding`` and
    # ``markdown`` are unlisted (unrestricted) and accept it without an edit.
    # ``design-conventions`` is the design knowledge graph's corpus
    # (``precis conventions import --manifest design-tree`` findings,
    # gr516958) — written on ``finding``, which is unrestricted anyway.
    # ``scratch`` is the opt-in throwaway space (gr568398): nodes tagged
    # ``SPACE:scratch`` self-retire past a TTL in the memory sweep —
    # probes, session scratch, drafts nobody must remember to delete.
    "SPACE": frozenset(
        {"research", "repo-dev", "personal", "design-conventions", "scratch"}
    ),
}

# Bare flag values that collide with a closed-vocab value. Maintained as
# a derived map so adding to ``_CLOSED_VOCAB`` automatically updates the
# rejection set.
_RESERVED_FLAGS: dict[str, str] = {
    v: f"{prefix}:{v}" for prefix, vals in _CLOSED_VOCAB.items() for v in vals
}

#: Closed axes a colliding bare flag never silently rewrites into
#: (gr802627): ``STATUS:``/``PRIO:`` spellings on a write run guarded
#: machinery — lifecycle transitions, claim and resolved-comment checks,
#: ``split_prio``'s column translation — that reads the raw tag list
#: before ``parse_strict`` sees it, so only an explicit ``AXIS:value``
#: may run it. ``WATCH:`` likewise *does* something — the watch worker
#: scans the axis and re-fetches each hit — so a stray ``daily`` must
#: not silently schedule a fetch. ``CACHE:`` rows are rendered cache
#: state (freshness reads the cache row's ``fresh_until``, never the
#: tag — ``precis-cache``), so a rewritten row would be inert. Other
#: single-reading axes rewrite the flag to the closed spelling (see
#: the bare-flag branch of :meth:`Tag.parse_strict`).
_FLAG_NO_REWRITE_AXES: frozenset[str] = frozenset({"STATUS", "PRIO", "CACHE", "WATCH"})


def _flag_collisions(s: str, kind: str | None) -> list[str]:
    """Sorted closed axes usable on ``kind`` that carry the bare-flag
    value ``s`` — the collision set a bare flag is judged against.

    Kinds listed in ``_KIND_ALLOWED_AXES`` collide only with axes they
    may carry (an axis the kind can't use can never shadow a closed
    spelling there); unscoped parses (``kind=None``) and unlisted
    kinds keep every registered axis a candidate, so the bare form is
    ambiguous wherever the value lives on several axes. Both
    :meth:`Tag.parse_strict` and :meth:`Tag.normalize_filter`'s dedup
    judge the flag by this one set (gr802627 review).
    """
    colliding = sorted(p for p, vals in _CLOSED_VOCAB.items() if s in vals)
    if kind is not None and (allowed := _KIND_ALLOWED_AXES.get(kind)) is not None:
        colliding = [p for p in colliding if p in allowed]
    return colliding


# Per-kind closed-axis whitelist. Kinds absent from this map accept
# every registered axis (backwards-compatible with existing corpora).
# Kinds present here are restricted to the listed axes — anything
# outside raises ``BadInput`` via :meth:`Tag.parse_strict`.
#
# The MCP critic flagged ``STATUS:open`` on a memory as a smell: the
# memory kind has no workflow state, so the tag is decorative and a
# filter query (``search(kind='todo', tags=['STATUS:open'])``) will
# never see it. Restricting axes per-kind catches the smell at the
# write boundary.
#
# The vocabulary here is conservative: every kind that genuinely uses
# a closed axis lists it; every kind that doesn't use any is omitted
# from the map (no restriction). See docs/precis-v2-skills/ for the
# narrative discipline each kind follows.
_KIND_ALLOWED_AXES: dict[str, frozenset[str]] = {
    # Workflow kinds — STATUS + priority. The planner-coroutine model tier
    # lives on ``meta.llm_tier`` (facet-normalized off the ``LLM:`` axis,
    # migration 0102) — not a tag — so it's no longer
    # listed here.
    # ``AUDIT`` lets a content-QA audit categorise a change-request todo
    # anchored at a draft chunk (missing-citation / empty-stub / …) so the
    # defect is filterable and the draft reader can badge it by category.
    # ``finding`` is unlisted (unrestricted), so it accepts AUDIT too.
    "todo": frozenset({"STATUS", "PRIO", "AUDIT", "SPACE"}),
    # AUDIT rides the skill_audit pass's ``fix:docs`` gripes
    # (``AUDIT:stale`` on the tracker, same mark as the skill anchor).
    "gripe": frozenset({"STATUS", "PRIO", "SPACE", "AUDIT"}),
    # Quest — the striving above the work (migration 0065). STATUS carries the
    # perpetual lifecycle (active/dormant/abandoned — never `done`); PRIO is the
    # striving weight that (from slice 2) flows down the `serves` DAG as the
    # reweighting field. No other closed axes.
    "quest": frozenset({"STATUS", "PRIO"}),
    # Job state machine — STATUS only. Priority is the ``refs.prio``
    # column the claim order reads (put/tag ``prio=``), never a PRIO:
    # tag row.
    "job": frozenset({"STATUS"}),
    # Free-form notes: confidence, topic, project, etc. are open tags
    # (``confidence-strong``, ``topic-noxrr``). ``DREAM:`` is provenance for
    # agent-authored (dreamed) memories (consolidated survivors + speculative
    # inspirations). ``STALE:`` is the argument-graph retraction-ripple
    # marker — system-set only, see ``_SYSTEM_WRITABLE_PREFIXES``.
    "memory": frozenset({"DREAM", "STALE", "SPACE", "AUDIT"}),
    # Anki cloze cards carry no closed axes — Anki owns scheduling, so
    # there is no STATUS / EASE / DUE review state here.
    "anki": frozenset(),
    # Conversation refs don't carry closed axes — conversations
    # aren't workflow objects. Any status belongs on the associated
    # todo.
    "conv": frozenset(),
    # Paper refs use SRC (primary vs secondary lit) and CACHE (pinned
    # vs re-ingested). STATUS doesn't apply — papers don't have a
    # workflow state. DREAM carries the ``acquire`` provenance tag the
    # gated dream ``acquire`` tool stamps on a freshly-minted stub.
    # AUDIT carries the bib_parse spliced-reference flag (gr572843) so
    # ``search(kind='paper', tags=['AUDIT:spliced-ref'])`` enumerates
    # papers whose parsed bibliography holds a flagged entry.
    "paper": frozenset({"SRC", "CACHE", "DREAM", "AUDIT"}),
    # Cache-backed kinds use CACHE (freshness state) and WATCH
    # (refresh interval for the nightly maintenance driver). The
    # MCP critic gripe:3681 phase 4 motivated WATCH — a closed-vocab
    # interval tag lets the cron sweep enumerate
    # ``search(tags=['WATCH:daily'])`` and refresh each match
    # without per-kind plumbing. ``math`` is intentionally left off
    # the WATCH axis: Wolfram results are deterministic and don't
    # drift, so refreshing them wastes API budget.
    "perplexity-research": frozenset({"CACHE", "WATCH"}),
    "perplexity-reasoning": frozenset({"CACHE", "WATCH"}),
    "websearch": frozenset({"CACHE", "WATCH"}),
    "web": frozenset({"CACHE", "WATCH"}),
    "youtube": frozenset({"CACHE", "WATCH"}),
    # Oracle refs (curated prompts/rubrics) are read-only references
    # with no workflow state.
    "oracle": frozenset(),
    # Skill refs ditto, plus AUDIT — the skill_audit pass (gr690436)
    # stamps ``AUDIT:stale`` on the skill anchor ref so the staleness
    # is filterable in search.
    "skill": frozenset({"SPACE", "AUDIT"}),
    # Patent refs use SRC (e.g. SRC:primary for the patent we ingested
    # direct, SRC:secondary for refs found via family-walk) and CACHE
    # (cluster-wide cache discipline). STATUS doesn't apply — patents
    # don't have a workflow lifecycle.
    "patent": frozenset({"SRC", "CACHE"}),
    # EDGAR filings are public record; SRC (primary/secondary provenance)
    # + CACHE (cluster cache discipline). No STATUS lifecycle. Company
    # name / ticker / form live in refs.meta + open tags, not closed axes.
    "edgar": frozenset({"SRC", "CACHE"}),
}

# ── categorizer axes (data/axes/*.yaml), ontology-v2 slice 0(d) ──────────
# The registry reads the categorizer yaml at import rather than duplicating
# its namespaces here (gr504808: an axis the hand-maintained table forgot
# was refused as "unknown closed-prefix axis" even though a pass writes it
# and facets render it). Two effects:
#
# * each axis id (uppercased) joins ``_CLOSED_VOCAB`` — unioned with a
#   code-side entry when both exist (TAPROOT is in both);
# * a ref-level axis joins each of its ``applies_to_kinds``/``opt_in_kinds``
#   kind's ``_KIND_ALLOWED_AXES`` set when that kind has one, so
#   ``tag(add=['MATERIAL:mof'])``/``search(kind='paper', tags=...)``
#   accept what the pass writes. Chunk-level axes stay registered for
#   filters but are never ref-tag writable — except the yaml's
#   ``ref_kinds`` opt-in, which whitelists a chunk-level namespace as a
#   ref tag on the listed kinds (``JUNK:`` on ``paper``, gr520915).
#
# Bookkeeping namespaces (``<NS>CASCADE`` markers, CHASETRIG, BIBMARK,
# SEV, NOTE, ...) are DECLARED_AXES — parse-checked only.
_CATEGORIZER_AXES = load_categorizer_axes()
for _axis_ns, _axis in _CATEGORIZER_AXES.items():
    _CLOSED_VOCAB[_axis_ns] = _CLOSED_VOCAB.get(_axis_ns, frozenset()) | _axis.values
    _ref_writable = _axis.ref_kinds | (
        _axis.kinds if _axis.level == "ref" else frozenset()
    )
    for _kind in _ref_writable:
        if _kind in _KIND_ALLOWED_AXES:
            _KIND_ALLOWED_AXES[_kind] = _KIND_ALLOWED_AXES[_kind] | {_axis_ns}
# _RESERVED_FLAGS is built above over the static table; rebuild it now that
# the yaml axes are merged, so a bare flag colliding with an axis value
# (``mof`` -> ``MATERIAL:mof``) still points at the closed form.
_RESERVED_FLAGS.update(
    {
        v: f"{prefix}:{v}"
        for prefix, vals in ((ns, ax.values) for ns, ax in _CATEGORIZER_AXES.items())
        for v in vals
    }
)


@dataclass(frozen=True, slots=True)
class CacheEntry:
    """A cache_state row."""

    ref_id: int
    provider: str
    request_hash: str
    model: str | None
    fetched_at: datetime
    fresh_until: datetime | None  # NULL = pinned
    cost_usd: float | None
    meta: dict[str, Any]
    #: sha256 (hex) of what the last fetch received (see ``WebHandler._fetch``
    #: for exactly what is hashed); ``None`` for a provider that records none
    #: or a page not re-fetched since migration 0202.
    content_sha256: str | None = None


# ---------------------------------------------------------------------------
# Insert payload types (mutable; not stored)
# ---------------------------------------------------------------------------


@dataclass
class ChunkInsert:
    """Payload for inserting a chunk. Mutable on purpose — callers build
    these incrementally during ingestion."""

    ord: int
    text: str
    slug: str | None = None
    token_count: int | None = None
    #: A pre-computed vector for the chunk's text; when set it must have
    #: exactly ``store.embedding_dim()`` entries (1024 for the seeded
    #: ``bge-m3`` default embedder) — a wrong length fails at the
    #: ``chunk_embeddings`` insert with a bare pgvector dim error
    #: (gr515091).
    embedding: list[float] | None = None
    density: Density | None = None
    meta: dict[str, Any] = field(default_factory=dict)


# Cross-layer constants: workers read these, so they live below handlers
# (import-linter contract "workers import store and utils, never handlers").

#: Chunk kind holding a todo's optional details body.
TODO_BODY_KIND = "todo_body"

#: Ref meta flag marking a patent family-stub ingest (biblio only, no
#: description/claim blocks). Absent (never ``False``) on a full ingest.
FAMILY_STUB_META_KEY = "family_stub"

#: Publish states that mean "a human key attested this claim".
SIGNED_FINDING_STATES = ("signed", "anchored", "publishing", "published")

#: The ``trust=`` facet's closed vocabulary — finding search
#: (``handlers.finding``), the link neighbourhood
#: (``_links_ops.neighbourhood``) and the ``/graph`` filter chips all
#: speak it. The predicate is ``precis.nanopub.overview.passes_trust``.
FINDING_TRUST_TIERS = ("verified", "signed", "disputed", "any")
