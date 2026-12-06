"""Deterministic candidate detectors for the graph garden.

Every function here is read-only: SQL over the live graph plus cheap
Python scoring, returning :class:`GardenCandidate` rows the proposer turns
into review-ledger proposals (or drops). No LLM calls, no writes — a
candidate is evidence, never a verdict.

The opt-in ``memory-review`` pass adds review debt, title shape, undated
absence and notation-canon signals. Expiry defaults are computed on read, using updated_at
plus the title/section shape's lifetime; put-side metadata and acknowledgements
are outside this pass. Incident suggestions retain only a verified dated
cause, fix and open uncertainty. No expiry authorizes retirement.

Bounds: each detector takes ``limit`` (max candidates emitted) and the
wide scans also take ``scan_cap`` (max refs inspected per kind per run).
The wide scans are windowed per kind past a saved cursor
(:attr:`DetectorRun.cursors`, persisted on the job's ``meta.garden``)
and wrap at the end, so successive runs walk every kind instead of
re-reading the oldest refs (gr504843). ``griped`` is the exception: its
queue scans descending, so it also saves the sweep's newest id —
complaints filed mid-sweep head the next window rather than waiting for
the wrap (gr657257). :func:`run_detectors` adds a
per-detector wall-clock deadline plus skip-and-continue on a Postgres
statement timeout, so one slow detector cannot zero the tick
(gr503580 — ``untagged`` did exactly that on the first prod run).

Similarity legs: the embedding leg joins ``card_combined`` chunks
against ``chunk_embeddings`` restricted to the *default* embedder
(``embedders.is_default``), so mixed-embedder rows never produce a
nonsense distance. The lexical leg is the same ``lexical_overlap`` +
normalized-name rules the taxon mint-time dedup uses
(``precis.utils.text`` / ``precis.taxonomy.nodes.dimension_clash`` —
this layer must not import handlers).

``restated_claim`` compares bounded sentence windows within one memory hub,
stopping at nested hubs so a shared root cannot make unrelated hubs peers.
Sentence vectors are ephemeral default-embedder reads, never stored embeddings.
Both semantic and lexical legs require a working embedder; outages are reported
as ``not_checked`` rather than silently weakening the evidence to lexical only.

The opt-in memory-review pass compares sources against recorded pre-touch
content. Git supplies file-backed section/symbol/skill snapshots; stored
entities need revision or STATUS-event evidence. Missing history is unknown,
not a stale claim. These signals have no apply-time re-check: their proposals
stay pending outside consumer review, and direct memory apply refuses them.

Detector bounds depend on what each detector collects. Per memory,
``dangling_mention`` keeps up to 20 matches, ``anchor_rot`` performs up to
20 lookups, and ``negative_undated`` and each drift detector examine up to
20 matching lines or anchors, respectively. ``notation`` keeps up to five
evidence hits and proposes one edit. ``grab_bag`` reads up to 32 sentence
spans, ``compact`` collects up to 128, and ``griped`` emits up to 40
rewrite spans. Memory proposals pin the target content SHA. DREAMs stay in the
duplicate/merge lane and never draw a rewrite candidate. Findings that
locate body text also pin the span as a ``payload.ops`` op —
``dangling_mention``, ``anchor_rot``, ``notation``,
``restated_claim``, ``griped``, ``host_facts``, every
``entity_claim_stale`` match and ``source_drift`` ``Source:``-line
matches — while ``negative_undated`` records each flagged line's
``span`` in ``evidence.lines`` and emits no ops, and ``grab_bag`` and
``compact`` pin their sentence spans in evidence instead of ops. The rest are node-level and carry no body
span: ``thread_shape``, ``title_shape``, ``review_due``, and a
``source_drift`` change reached through a ``cites`` edge, where link
provenance names the section rather than a body line, so the evidence
pins the link ID and section address instead of an op span.
``dangling_mention`` is one handle scan over live bodies joined to retired
refs — mention edges only target live refs and disappear at retirement; a
tombstone successor must resolve to a live ref within 16 cycle-checked
hops, keeping converted kinds' redirect, and a successor that is a verified
duplicate (merge-made redirect to the recorded winner, or a same-title
``supersedes`` — ``evidence.mentions[].duplicate_successor``) applies with
no model call (``garden.applied='mention'``, gr564554). Short handle-shaped
tokens need reference context because GPIO pins and other domain terms can
share their spelling (gr761704). ``grab_bag`` flags a
multi-claim title smell or >=4 top-level items whose sentence embeddings
cluster into >=3 groups; the reviewed split mints atomic children pinned to
the detector's sentence spans, then retires the parent
(``meta.split_into``) or shrinks it to a <=3-line summary. Its
``evidence.homes`` names, per span, the nearest other live memory the
bounded approximate ANN probe found above the cluster leg's same-topic
bar, and that memory's hub: the evaluator links a claim its home already
states, or parents the child on the home's hub (``children[].hub``),
instead of copying it under the container (gr674663). The probe is a
hint, not a census — a span with no listed home is "none found", never
proof no owner exists, so a miss leaves ownership inconclusive rather
than container-owned (gr800411).
``thread_shape`` covers tagged thread children: a missing ``Left:``,
terminal linked work, or a Left-line sha confirmed on ``origin/prod``
proposes supersede by the nearest live ancestor with a current ``Left:``,
else retire — detection edits nothing; the sha-on-prod check is documented
in ``precis-gardener-help``. ``anchor_rot`` caps each body at
:data:`ANCHOR_MATCH_CAP` (20) lookups — Python file/symbol anchors and
dotted qualnames, repo paths, Markdown sections and fragments, and mixed
letter-and-digit commit shas of at least seven characters — against
committed ``main``, pinning the memory sha and the main sha; unverifiable
classes are ``not_checked``, never rot evidence, a body with only
unverifiable anchors emits nothing, and a live sha proves existence, not
that the claim around it stays current. ``compact`` owes a per-sentence
keep/move/drop plan before retirement
(:func:`precis.graph.garden.apply.apply_compact`); ``griped`` (gr657257)
drains the reader-complaint queue newest first, one ``rewrite`` candidate
per memory the complaint marks ``fix: me<N> (<reason>)`` — a bare handle in
prose is evidence, never a mint (gr682861) — exempt from the
freshly-considered skip. Memory detectors
carry their own action sets and prompt version so their rules cannot reopen
v2 rejections, and apply of rewrite/supersede/retire/split sits behind the
default-off ``PRECIS_GARDEN_MEMORY_APPLY`` consumer gate.

``review_due`` reasons in order: expired, never-reviewed (a demotion voids
the stamp), sha-changed, prompt-version-bumped, then aged; a current review
is a ``kg-review`` trust act on the pinned sha under the current
``MEMORY_PROMPT_VERSION``. Reference and gotchas age after 30 days,
runbooks after 60; workflow and rulings age past ``meta.review_by``;
threads carry no age review. Expiry shapes give threads, handoffs, resumes
and snapshot-titled nodes 14 days and incidents/campaigns 90
(:func:`precis.utils.memory_threads.memory_expiry_shape`); ``meta.expires``
overrides the shape (null disables) and malformed ``meta.expires``,
``meta.review_by`` or stamp dates are ``not_checked``. A ``no-change``
verdict stamps ``kg-review:<model>:<date>:ok`` on the pinned sha; an
accepted change files a ``memory-review`` todo, the detector having no
apply door (gr732278). ``restated_claim`` embeds a bounded window (128
sentences, 20 per node) inside one ``section:index`` hub's live ``part-of``
subtree — nested hubs stop the window — skipping headings, the title,
``Source:``/``Left:``/``Meta:`` lines and sentences shorter than eight
words; whole-body duplicates stay merge candidates. The keeper ranks
``section:reference``, then ``section:gotchas``, then ``section:threads``,
then the lower ref id, and the rewrite replaces each redundant sentence
with ``See me<keeper>.``; both spans and both node shas are pinned.
``title_shape`` flags slug and path-like titles, titles over sixteen
words and dated snapshots on thread nodes; ``negative_undated`` flags
absence wording with no date on that line — a deterministic content-word
proxy, not a verified search; ``notation`` proposes one anchored canon
fix per memory per pass, skipping quoted spans, DOI entries, code and math, with
``formula-ascii-subscript`` never flagged. ``source_drift`` and repo-backed
``entity_claim_stale`` evidence record the old and new content SHAs and
the two Git commits that locate those snapshots. Stored entities can
qualify through a verified revision chain, a recorded STATUS transition,
or a previous machine role that differs from the current role. STATUS and
role changes can establish drift without paired content SHAs. Both drift
detectors record missing history as ``not_checked``. ``host_facts`` (gr560767) flags
a sentence naming a census machine with a state verb and neither an ISO
date nor a machine handle — one fact one ref: verified current state
belongs on the ``machine`` ref; the memory keeps the dated event plus
the handle.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import partial
from itertools import islice
from typing import TYPE_CHECKING, Any

import numpy as np
from psycopg.errors import QueryCanceled

from precis.graph.garden._anchors import AnchorResolver, ProdAncestry
from precis.graph.garden._drift_refs import ref_change
from precis.graph.garden._drift_repo import RepoDriftResolver
from precis.reading.concepts import normalize_name
from precis.store._mappers import _coerce_vector
from precis.taxonomy.nodes import dimension_clash
from precis.todo import BLOCKER_TERMINAL_STATUSES, TERMINAL_TODO_STATUSES
from precis.utils.deadline import DeadlineExceeded, call_with_deadline, deadline_at
from precis.utils.handle_registry import (
    CODE_LEN,
    NAV_SEL_PATTERN,
    TABLE_SEL_PATTERN,
    try_format,
)
from precis.utils.handle_registry import parse as parse_handle
from precis.utils.lexical import content_words, lexical_overlap
from precis.utils.memory_threads import (
    CAMPAIGN_RANGE_TITLE,
    INDEX_TAG,
    THREADS_TAG,
    effective_expiry,
    first_left,
    left_is_done,
    memory_expiry_shape,
)
from precis.utils.mentions import BARE_HANDLE_PATTERN, DRAFT_MARKUP_PATTERN

if TYPE_CHECKING:
    from psycopg import Connection

    from precis.store.store import Store

log = logging.getLogger(__name__)

#: Ref kinds the gardener gardens. taxon (the taxonomy DAG), concept and
#: memory are the kinds the spec's passes name; papers/findings/jobs are
#: deliberately out — they have their own upkeep lanes.
GARDEN_KINDS: tuple[str, ...] = ("taxon", "concept", "memory")

#: Embedding-leg distance floor for duplicate candidates — the same
#: "same term, reworded" bar as the taxon mint-time dedup refusal
#: (``handlers.taxon.DEDUP_MAX_DISTANCE``; re-stated, not imported,
#: because this layer must not reach into handlers).
DUP_MAX_DISTANCE = 0.25

#: Which chunk's vector the dup embedding leg compares, per kind (default
#: ``card_combined``). A memory's card is its title cut to 80 chars and
#: dream memories open alike, so memories compare their body (gr504843).
DUP_VECTOR_CHUNK: dict[str, str] = {"memory": "memory_body"}

#: Content-word Jaccard on card text for the lexical leg — the
#: nearest-sibling refusal's fallback bar (``SIBLING_MIN_OVERLAP``).
DUP_MIN_LEXICAL = 0.7

#: Name length bound of :func:`short_sibling_pair`, in content words.
SHORT_SIBLING_MAX_WORDS = 2

#: The reject reason that rule records — machine-readable, counted per
#: detector by ``precis garden stats``.
SIBLING_REJECT_REASON = "sibling_distinct_names"

#: Relink-narrowing floor (graph-gardener-value §3, 2026-10-21 ruling).
#: An orphan taxon whose nearest start node sits *inside* this card-cosine
#: distance is dropped: within the fisheye ``+recall`` rung's distance
#: floor (``eye_render._RECALL_MAX_DISTANCE``; re-stated like
#: ``DUP_MAX_DISTANCE`` — this layer must not reach into render code) the
#: index already lists that start node as a neighbour, so a
#: ``specialises`` proposal to it restates what retrieval recomputes on
#: demand. Past it the pair never co-retrieves, so the edge holds
#: something RAG cannot. A taxon with no card vector keeps — the index
#: has nothing to offer it either way.
RELINK_MIN_DISTANCE = 0.6

#: Redundant-link bars (graph-gardener-value §3, same ruling): a machine
#: ``related-to`` edge whose endpoints are mutual top-``PRUNE_TOP_K``
#: card-vector neighbours *and* inside ``PRUNE_MAX_DISTANCE`` duplicates
#: the index — the ``+recall`` rung lists the pair for each other anyway
#: — so it is a prune proposal. ``PRUNE_MAX_DISTANCE`` shares the
#: recall-floor justification of ``RELINK_MIN_DISTANCE``, kept as its own
#: constant so the two passes can diverge.
PRUNE_TOP_K = 5
PRUNE_MAX_DISTANCE = 0.6

#: redundant_link probes neighbours for this many pairs per statement,
#: closest pairs first, and stops probing past ``PRUNE_PROBE_BUDGET_S`` —
#: under :data:`DETECTOR_DEADLINE_S` so a slow index returns the
#: candidates found so far instead of none (gr504843).
PRUNE_PROBE_BATCH = 32
PRUNE_PROBE_BUDGET_S = 40.0

#: A live node untouched, unlinked and unviewed for this many days is a
#: prune candidate (proposal only — retire stays a human decision).
STALE_DAYS = 180

#: Relations that record provenance — where a node came from, what
#: replaced or corrected it. The edge stays true after either end
#: retires, so a retired endpoint never makes it a dangling-edge
#: candidate (gr504843: ``supersedes`` → retired paper is by design).
PROVENANCE_RELATIONS: frozenset[str] = frozenset(
    {
        "supersedes",
        "superseded-by",
        "superseded-in",
        "derived-from",
        "derived-into",
        "fixes",
        "fixed-by",
        "retracts",
        "retracted-by",
        "corrects",
        "corrected-by",
        "cites",
        "cited-by",
    }
)

#: Kinds whose retired refs are history, not dead nodes: a done todo or a
#: retired agentlog/job is the record of how its live neighbour was made.
HISTORY_KINDS: frozenset[str] = frozenset({"agentlog", "todo", "job"})

#: Normalized titles shorter than this never pair two papers — equal
#: short titles ("Editorial", "Introduction") say nothing about identity.
PAPER_MIN_TITLE_CHARS = 20

#: A node considered-and-unchanged within this many days is left out of
#: candidate sets — a fresh review stamp supersedes re-proposal (the
#: ``kg-review:<model>:<date>:<verdict>`` stamp on the trust ledger;
#: ``0`` disables the skip).
CONSIDERED_DAYS = 30
#: Per-detector wall-clock budget inside :func:`run_detectors`
#: (gr503580). Past it the detector is *abandoned* — the daemon thread
#: keeps running until its queries hit the role's ``statement_timeout``
#: and the pool reclaims the connections, exactly like the scheduler's
#: per-cadence bound. Bounded scans finish in seconds; 60 s is already
#: ~30x a healthy detector's time and stays well under the 120 s
#: ``agent_rw`` statement timeout that ends the abandoned work.
DETECTOR_DEADLINE_S = 60.0

#: How many same-kind refs must already carry a namespace before its
#: absence elsewhere is a tag-sweep candidate (avoids proposing a
#: namespace nobody uses).
TAG_SWEEP_MIN_SEEDED = 1

_DETECTOR_BY_PASS = {
    "merge": ("dup_pair",),
    "split": ("polysemy",),
    "relink": ("orphan",),
    "prune": ("dangling_edge", "cycle_edge", "stale", "redundant_link"),
    "tag-sweep": ("untagged",),
    "siblings": ("sibling_confusion",),
    "paper-identity": ("paper_identity",),
    "memory": (
        "dangling_mention",
        "thread_shape",
        "anchor_rot",
        "compact",
        "grab_bag",
        "griped",
    ),
    "memory-change": ("entity_claim_stale", "source_drift"),
    "memory-review": (
        "entity_claim_stale",
        "negative_undated",
        "notation",
        "restated_claim",
        "review_due",
        "source_drift",
        "title_shape",
    ),
    # One-off host pass (gr560767): the census sync is the operator's
    # hand step, then this pass rewrites host prose to dated events.
    "host-facts": ("host_facts",),
    # Claim-level grounding ledger (gr634485, gr634486): writes its own
    # review rows and, for definitively ungrounded claims, repair
    # proposals through the shared garden ledger.
    "memory-grounding": ("grounding_audit",),
}

#: Passes ``all`` skips. Memory detectors spend proposer calls, so a job
#: must name their pass explicitly. The cadence can select memory-change
#: independently of the full memory-review pass (gr732277).
OPT_IN_PASSES: frozenset[str] = frozenset(
    {"memory", "memory-change", "memory-review", "host-facts", "memory-grounding"}
)

#: Job ``params.pass`` values → detectors. ``all`` runs everything not opt-in.
PASS_CHOICES: tuple[str, ...] = tuple(_DETECTOR_BY_PASS) + ("all",)


@dataclass(frozen=True, slots=True)
class GardenCandidate:
    """One deterministic upkeep signal — the proposer's input.

    ``target_kind``/``target_id`` is the reviews-ledger target the
    proposal will be written against (``ref`` or ``link``);
    ``other_id`` is the second party of a pair proposal (merge winner,
    relink parent, …). ``key`` is the dedup handle: one pending proposal
    per key (see :mod:`precis.graph.garden.proposals`).
    """

    detector: str
    action: str  # merge | split | relink | prune | tag | rewrite | supersede | retire
    target_kind: str  # 'ref' | 'link' (reviews.target_kind)
    target_id: int
    other_id: int | None = None
    title: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)
    payload: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        key = f"{self.action}:{self.target_kind}:{self.target_id}:{self.other_id or 0}"
        if self.detector == "anchor_rot":
            # A mention rewrite is a different question on the same body;
            # repo movement can also change an anchor verdict without an edit.
            return f"{key}:anchor_rot:{self.payload.get('main_sha') or 'unavailable'}"
        if self.detector in {"review_due", "title_shape", "negative_undated"}:
            # Independent questions about the same unchanged body must not
            # suppress one another's proposals or rejections.
            if self.detector == "review_due":
                # No-change today must not suppress later expiry or another
                # review cycle on content that has not been edited.
                generation = (
                    self.evidence.get("reason"),
                    self.evidence.get("reviewed_at"),
                    self.evidence.get("expires"),
                    self.evidence.get("review_by"),
                    self.evidence.get("review_state"),
                )
                return f"{key}:review_due:" + ":".join(
                    str(v or "none") for v in generation
                )
            return f"{key}:{self.detector}"
        if self.detector == "notation":
            # One anchored fix per (memory, code, token): applying the
            # proposed edit changes the body, so the next pass re-detects
            # the following hit as a different key instead of re-asking
            # the settled question on the changed text.
            hits = self.evidence.get("hits")
            if isinstance(hits, list) and hits and isinstance(hits[0], dict):
                first = hits[0]
                token = str(first.get("token") or "")
                digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]
                return f"{key}:notation:{first.get('code')}:{digest}"
            return f"{key}:notation"
        if self.detector in {"source_drift", "entity_claim_stale"}:
            return f"{key}:{self.detector}:{self.payload['evidence_sha']}"
        if self.detector == "griped":
            # The question a reader gripe asks re-opens whenever its story,
            # route or named contents move; distinct complaints on one
            # memory are distinct keys (evidence_sha covers both).
            return f"{key}:griped:{self.payload.get('evidence_sha') or 'none'}"
        if self.detector == "host_facts":
            # A census fact changing (the sync, a hand put) is new evidence
            # on the same body — a distinct proposal question.
            return f"{key}:host_facts:{self.payload.get('evidence_sha') or 'none'}"
        if self.detector == "grounding_audit" and self.action != "audit":
            # A grounding repair is a question about one claim span on one
            # audited revision: repairs for different spans (or a new audit
            # of changed content) must not collide on one memory's key.
            span = self.payload.get("span")
            span_key = (
                "-".join(str(int(v)) for v in span[:2])
                if isinstance(span, list) and len(span) >= 2
                else "none"
            )
            return (
                f"{key}:grounding_audit:"
                f"{self.payload.get('audit_sha') or 'none'}:{span_key}"
            )
        return key


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _ref_terms(meta: dict[str, Any], title: str) -> frozenset[str]:
    """Normalized name set of a node: title + ``meta.name`` + aliases."""
    terms = {normalize_name(title)}
    name = meta.get("name")
    if isinstance(name, str) and name:
        terms.add(normalize_name(name))
    for a in meta.get("aliases") or []:
        if isinstance(a, str) and a:
            terms.add(normalize_name(a))
    return frozenset(t for t in terms if t)


def _names(meta: dict[str, Any], title: str) -> list[str]:
    """A node's raw names: title, ``meta.name`` and aliases."""
    raw = [title, meta.get("name"), *(meta.get("aliases") or [])]
    return list(dict.fromkeys(str(n) for n in raw if isinstance(n, str) and n))


_WORDS = re.compile(r"[a-z0-9]+")


def _without_names(text: str, names: list[str]) -> str:
    """``text`` lowercased with the node's own names cut out, as a word
    string — what is left of a definition once its name is removed."""
    out = text.lower()
    for name in sorted(names, key=len, reverse=True):
        out = out.replace(name.lower(), " ")
    return " ".join(_WORDS.findall(out))


def _text_evidence(
    ta: str, ma: dict[str, Any], tb: str, mb: dict[str, Any]
) -> dict[str, Any]:
    """Name and definition evidence for a taxon/concept pair, kept apart
    (gr504843). The old single ``lexical_overlap`` ran on name +
    definition, so legacy placeholder definitions ("Pedal: a component
    category, carried over from the legacy … registry") scored Pedal and
    Wheel 0.833 and the proposer read it as name agreement.

    ``name_overlap`` compares titles/names/aliases; ``definition_overlap``
    the definitions; ``definition_template`` marks two definitions that
    are the same text once each node's own name is cut out while the
    names share no term — a placeholder, evidence of nothing."""
    na, nb = _names(ma, ta), _names(mb, tb)
    ev: dict[str, Any] = {
        "name_overlap": round(lexical_overlap(" ".join(na), " ".join(nb)), 3)
    }
    da, db = str(ma.get("definition") or ""), str(mb.get("definition") or "")
    if da and db:
        ev["definition_overlap"] = round(lexical_overlap(da, db), 3)
        rest = _without_names(da, na)
        if (
            rest
            and rest == _without_names(db, nb)
            and _ref_terms(ma, ta).isdisjoint(_ref_terms(mb, tb))
        ):
            ev["definition_template"] = True
    return ev


def short_sibling_pair(store: Store, a: int, b: int) -> bool:
    """The short-sibling rule (gr504843): True when ``a`` and ``b`` are
    taxa under one parent, each named in at most
    :data:`SHORT_SIBLING_MAX_WORDS` content words, with no word shared
    across their names and aliases — distinct children of one family,
    not one term minted twice. Reviews 8288 (Pedal/Wheel), 8300
    (Height/Width) and 8302 (Hose/Pipe) are this shape; their cards embed
    0.15-0.18 apart because family siblings share definition wording.

    Why the word bound: the one embedding-only sibling merge a judge
    approved on prod (460157 "Price per gram" into 460129 "Cost per unit
    mass") has 2 and 3 content words; requiring both names short keeps
    it a candidate. Same-name duplicates share a word and never match."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id, title, meta FROM refs "
            "WHERE ref_id = ANY(%s) AND kind = 'taxon'",
            ([a, b],),
        ).fetchall()
    if len(rows) != 2:
        return False
    nodes = {int(r[0]): (str(r[1] or ""), r[2] or {}) for r in rows}
    parents = _taxon_parents(store, [a, b])
    if not parents.get(a, set()) & parents.get(b, set()):
        return False
    words = []
    for rid in (a, b):
        title, meta = nodes[rid]
        head = content_words(str(meta.get("name") or title))
        if not head or len(head) > SHORT_SIBLING_MAX_WORDS:
            return False
        words.append(
            frozenset().union(*(content_words(n) for n in _names(meta, title)))
        )
    return words[0].isdisjoint(words[1])


def _taxon_parents(store: Store, ids: list[int]) -> dict[int, set[int]]:
    """``{taxon: its live parents}`` over the specialises/generalises
    edges, for the ``siblings_under`` evidence."""
    if not ids:
        return {}
    from precis.store._taxon_ops import _EDGES

    with store.pool.connection() as conn:
        rows = conn.execute(
            f"WITH {_EDGES} SELECT child, parent FROM e WHERE child = ANY(%s)",
            (sorted(set(ids)),),
        ).fetchall()
    out: dict[int, set[int]] = {}
    for child, parent in rows:
        out.setdefault(int(child), set()).add(int(parent))
    return out


def _cosine(a: Any, b: Any) -> float:
    na, nb = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    denom = float(np.linalg.norm(na) * np.linalg.norm(nb))
    if denom == 0:
        return 1.0
    return 1.0 - float(np.dot(na, nb)) / denom


def _card_vectors(store: Store, ref_ids: list[int]) -> dict[int, list[float]]:
    """``{ref_id: vector}`` — the default-embedder ``card_combined``
    embedding for each ref that has one."""
    if not ref_ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT c.ref_id, ce.vector FROM chunk_embeddings ce "
            "JOIN chunks c ON c.chunk_id = ce.chunk_id "
            "  AND c.chunk_kind = 'card_combined' AND c.retired_at IS NULL "
            "JOIN embedders em ON em.name = ce.embedder AND em.is_default "
            "WHERE c.ref_id = ANY(%(ids)s) AND ce.status = 'ok' "
            "  AND ce.vector IS NOT NULL",
            {"ids": list(ref_ids)},
        ).fetchall()
    out: dict[int, list[float]] = {}
    for ref, raw in rows:
        vec = _coerce_vector(raw)
        if vec is not None:
            out[int(ref)] = vec
    return out


def _top_k_card_neighbours(
    store: Store,
    ref_ids: set[int],
    vecs: dict[int, list[float]],
    *,
    k: int,
) -> dict[int, frozenset[int]]:
    """``{ref_id: its top-``k`` neighbour ref_ids}`` against the live card
    index, same ``card_combined`` / default-embedder scope as
    :func:`_card_vectors`. Refs without a card vector are absent from the
    result (no neighbours to compare).

    One statement for the whole batch: a LATERAL ANN probe per endpoint
    on one connection with the filtered-ANN settings applied once — the
    per-endpoint round trip and connection checkout was what pushed
    redundant_link past its 60 s deadline (gr504843)."""
    from precis.store._chunks_ops import _prepare_filtered_ann

    ids = [rid for rid in sorted(ref_ids) if vecs.get(rid) is not None]
    if not ids:
        return {}
    with store.pool.connection() as conn:
        # Filtered-ANN under-fill guard (see _prepare_filtered_ann): card
        # chunks are a minority of the index, so a plain HNSW scan can
        # return fewer than k card rows.
        _prepare_filtered_ann(conn, k * 2)
        rows = conn.execute(
            "SELECT q.rid, n.ref_id FROM unnest(%(ids)s::bigint[], "
            "  %(vs)s::text[]) WITH ORDINALITY AS q(rid, v, o) "
            "CROSS JOIN LATERAL ("
            "  SELECT c.ref_id, ce.vector <=> q.v::vector AS d FROM chunks c "
            "  JOIN chunk_embeddings ce ON ce.chunk_id = c.chunk_id "
            "    AND ce.status = 'ok' AND ce.vector IS NOT NULL "
            "  JOIN embedders em ON em.name = ce.embedder AND em.is_default "
            "  WHERE c.chunk_kind = 'card_combined' AND c.retired_at IS NULL "
            "    AND c.ref_id <> q.rid "
            "  ORDER BY ce.vector <=> q.v::vector LIMIT %(n)s) n "
            "ORDER BY q.o, n.d",
            {
                "ids": ids,
                # pgvector text form — one text[] binds the whole batch.
                "vs": ["[" + ",".join(map(str, vecs[rid])) + "]" for rid in ids],
                "n": k * 2,
            },
        ).fetchall()
    tops: dict[int, list[int]] = {rid: [] for rid in ids}
    for rid, other in rows:
        top = tops[int(rid)]
        if int(other) not in top and len(top) < k:  # >1 card chunk per ref
            top.append(int(other))
    return {rid: frozenset(top) for rid, top in tops.items()}


def _start_node_ids(store: Store) -> list[int]:
    with store.pool.connection() as conn:
        return [
            int(r[0])
            for r in conn.execute(
                "SELECT ref_id FROM refs WHERE kind = 'taxon' "
                "AND retired_at IS NULL AND meta->>'start' = 'true' "
                "ORDER BY ref_id"
            ).fetchall()
        ]


def freshly_considered(
    store: Store,
    ref_ids: list[int],
    link_ids: list[int],
    *,
    days: int = CONSIDERED_DAYS,
) -> set[tuple[str, int]]:
    """``{(target_kind, target_id)}`` of the given refs/links that were
    considered within ``days`` and have not changed since — a ``consider``
    act in the window whose ``expected_sha`` equals the target's content
    sha now, while the stamp still reads ``considered`` (a demote or a
    content edit re-opens the node).

    The review's date is the stamp's ``payload.kg_review.date`` when the
    act carries one — a reviewer may stamp a review older than the act's
    recording time — else the revision's ``at``.
    """
    if not ref_ids and not link_ids:
        return set()
    fresh = (
        "coalesce((a->'payload'->'kg_review'->>'date')::date, "
        "(r.at AT TIME ZONE 'UTC')::date) "
        ">= ((now() - make_interval(days => %(days)s)) "
        "     AT TIME ZONE 'UTC')::date"
    )
    out: set[tuple[str, int]] = set()
    with store.pool.connection() as conn:
        for kind, table, pk, ids in (
            ("ref", "refs", "ref_id", ref_ids),
            ("link", "links", "link_id", link_ids),
        ):
            if not ids:
                continue
            rows = conn.execute(
                f"SELECT DISTINCT r.target_id FROM revisions r "
                f"JOIN {table} t ON t.{pk} = r.target_id "
                f"CROSS JOIN LATERAL jsonb_array_elements(r.trust_acts) a "
                f"WHERE r.target_kind = '{kind}' AND r.target_id = ANY(%(ids)s) "
                f"  AND t.trust_confidence = 'considered' "
                f"  AND a->>'action' = 'consider' "
                f"  AND a->>'expected_sha' = precis_target_sha('{kind}', r.target_id) "
                f"  AND {fresh}",
                {"ids": list(ids), "days": days},
            ).fetchall()
            out.update((kind, int(r[0])) for r in rows)
    return out


# ---------------------------------------------------------------------------
# merge pass — duplicate nodes
# ---------------------------------------------------------------------------


def _scan_window(
    store: Store, kind: str, *, after: int, size: int
) -> tuple[list[int], int]:
    """The next ``size`` live ``kind`` ref ids past ``after`` (ascending)
    and the cursor to save: the window's last id, or ``0`` when the window
    reached the end of the kind — the next run wraps to the start."""
    with store.pool.connection() as conn:
        ids = [
            int(r[0])
            for r in conn.execute(
                "SELECT ref_id FROM refs WHERE retired_at IS NULL AND kind = %s "
                "AND (kind <> 'agentlog' OR meta->>'trace' IS DISTINCT FROM 'search') "
                "AND ref_id > %s ORDER BY ref_id LIMIT %s",
                (kind, after, size),
            ).fetchall()
        ]
    return ids, (ids[-1] if len(ids) >= size else 0)


_MEMORY_HANDLE = re.compile(r"\b[a-zA-Z]{2}[0-9]{1,19}\b")


def memory_handle_mentions(body: str, handle: str) -> list[re.Match[str]]:
    """The dangling-mention token predicate, narrowed to one record handle.

    Bare prose tokens count as mentions product-wide (gr702966): the
    web reader autolinks them, the write-time sync links and warns on
    them, and the retire guard here counts them. The
    :func:`dangling_mention_candidates` sweep is stricter — see
    :func:`_reference_handle_matches`.
    """
    wanted = parse_handle(handle)
    return [
        m for m in _MEMORY_HANDLE.finditer(body) if parse_handle(m.group()) == wanted
    ]


# Match complete markup first so its labels and external destinations do
# not fall through to the prose grammar. Reuse the shared bare-token
# boundaries to keep path segments and hyphenated compounds literal.
_REFERENCE_CONTEXT = re.compile(
    DRAFT_MARKUP_PATTERN.pattern + "|" + BARE_HANDLE_PATTERN.pattern
)
_REFERENCE_SELECTOR = rf"~(?:{NAV_SEL_PATTERN}|{TABLE_SEL_PATTERN})"
_MARKUP_HANDLE = re.compile(rf"[A-Za-z]{{2}}[0-9]{{1,19}}(?:{_REFERENCE_SELECTOR})?")
# A sentence-ending period is fine. A dotted suffix or incomplete range
# is still part of the address, as are units in e.g. PA3~2mm.
_PROSE_SELECTOR = re.compile(
    rf"""~{NAV_SEL_PATTERN}(?=$|[\s,;:!?)}}\]'"`]|\.(?![\w.]))"""
)


def _reference_handle_matches(body: str) -> list[re.Match[str]]:
    """Return the base handle spans eligible for a dangling-mention rewrite."""
    found: list[re.Match[str]] = []
    for context in _REFERENCE_CONTEXT.finditer(body):
        bare = context.group("bhandle")
        if bare is not None:
            start, end = context.span("bhandle")
            if body.startswith("~", end):
                if _PROSE_SELECTOR.match(body, end) is None:
                    continue
            elif len(bare) - CODE_LEN < 4 or not bare.islower():
                # Match the four-digit floor used for bare export citations.
                continue
        else:
            group = next(g for g in ("auth", "tgt", "bare") if context[g] is not None)
            address = context.group(group)
            if _MARKUP_HANDLE.fullmatch(address.strip()) is None:
                continue
            start = context.start(group) + len(address) - len(address.lstrip())
        match = _MEMORY_HANDLE.match(body, start)
        if match is not None:
            found.append(match)
    return found


#: Bound redirect reads and per-memory prompt evidence independently of scan_cap.
SUCCESSOR_MAX_HOPS = 16
MENTION_MATCH_CAP = 20
ANCHOR_MATCH_CAP = 20
#: Commit tokens read off one Left line before the ancestry cap gives up —
#: a single sha already on origin/prod makes the whole line stale work.
THREAD_COMMIT_CHECK_CAP = 5

# Explicit code/document syntax limits prose false positives. Dotted names
# must name a package in the pinned tree, even inside code spans; arbitrary
# domains and metadata fields are not Python symbols. Alternatives consume
# entire anchors so a hash in a filename or dotted suffix is not checked twice.
_ANCHOR_PATH = r"(?:[\w.-]+/)*[\w.-]+"
_ANCHOR_QUAL = r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*"
_MEMORY_ANCHOR = re.compile(
    rf"(?P<python_path>{_ANCHOR_PATH}\.py)::(?P<symbol>{_ANCHOR_QUAL})"
    rf"|(?P<doc>{_ANCHOR_PATH}\.(?:md|markdown))"
    r"(?:`?[ \t]*§[ \t]*`?(?P<section>[^`\n;]+)"
    r"|(?P<fragment>\#[\w-]+))"
    rf"|(?<![\w/])(?P<path>(?:docs|scripts)/{_ANCHOR_PATH})"
    rf"|`(?![^`\n]+\.(?:md|markdown|py|js|json|yaml|toml|txt)`)"
    rf"(?:main::)?(?P<dotted>{_ANCHOR_QUAL}\.[A-Za-z_]\w*)`"
    rf"|(?<![\w./`:])(?:main::)?(?P<project>{_ANCHOR_QUAL}\.[A-Za-z_]\w*)"
    r"(?![\w`]|\.[A-Za-z_])"
    r"|\b(?P<commit>(?=[a-fA-F0-9]*[a-fA-F])(?=[a-fA-F0-9]*[0-9])"
    r"[a-fA-F0-9]{7,40})\b"
)


def _anchor_lookup(match: re.Match[str]) -> tuple[str, str, str | None]:
    """Translate a prose match to one resolver lookup, without guessing repairs."""
    if path := match.group("python_path"):
        return "python", path, match.group("symbol")
    if doc := match.group("doc"):
        return (
            "section",
            doc,
            (match.group("section") or match.group("fragment")).strip(),
        )
    if path := match.group("path"):
        return "path", path.rstrip("."), None
    if dotted := match.group("dotted") or match.group("project"):
        return "python", dotted, None
    return "commit", match.group("commit"), None


def _memory_anchor_matches(
    body: str, python_packages: set[str]
) -> Iterator[re.Match[str]]:
    """Scan inside section prose too: a title must not hide a later anchor."""
    pos = 0
    while match := _MEMORY_ANCHOR.search(body, pos):
        dotted = match.group("dotted") or match.group("project")
        if not dotted or dotted.partition(".")[0] in python_packages:
            yield match
        pos = match.start("section") if match.group("section") else match.end()


def anchor_rot_candidates(
    store: Store,
    *,
    scan_cap: int = 2000,
    limit: int = 50,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
) -> list[GardenCandidate]:
    """Report missing repo anchors, pinned to memory content and local main.

    The dispatcher supplies the detector deadline. Each body gets at most
    ``ANCHOR_MATCH_CAP`` lookups, including successful/unavailable ones, so
    long bodies cannot multiply git/index work without bound. Git blobs feed
    the existing indexes: a dirty checkout cannot masquerade as the main SHA.
    Unavailable classes go into ``not_checked`` alongside verified failures;
    a body with only unavailable anchors emits no rot proposal. A missing
    anchor is evidence only: the evaluator decides rename/removal/history.
    """
    from precis.content import stood_down

    if message := stood_down("memory", "anchor rot candidates"):
        import logging

        logging.getLogger(__name__).info(message)
        return []

    if limit <= 0 or scan_cap <= 0:
        return []
    key = "anchor_rot:memory"
    window, nxt = _scan_window(
        store, "memory", after=(cursors or {}).get(key, 0), size=scan_cap
    )
    resolver: AnchorResolver | None = None
    out: list[GardenCandidate] = []
    for rid, body, sha in _memory_bodies(store, window):
        if not _MEMORY_ANCHOR.search(body):
            continue
        if resolver is None:
            resolver = AnchorResolver()
        matches = list(
            islice(
                _memory_anchor_matches(body, resolver.python_packages),
                ANCHOR_MATCH_CAP + 1,
            )
        )
        if not matches:
            continue
        anchors: list[dict[str, Any]] = []
        unchecked: list[dict[str, Any]] = []
        ops: list[dict[str, Any]] = []
        for match in matches[:ANCHOR_MATCH_CAP]:
            kind, target, detail = _anchor_lookup(match)
            exists, tried = resolver.check(kind, target, detail)
            if exists is True:
                continue
            info = {
                "anchor": match.group(),
                "kind": kind,
                "span": [match.start(), match.end()],
                "context": body[max(0, match.start() - 300) : match.end() + 300],
                "tried": tried,
            }
            if exists is None:
                unchecked.append(info)
                continue
            anchors.append(info)
            ops.append({"find": match.group(), "text": None, "span": info["span"]})
        if anchors:
            out.append(
                GardenCandidate(
                    detector="anchor_rot",
                    action="rewrite",
                    target_kind="ref",
                    target_id=rid,
                    title=f"me{rid} names missing repo anchors",
                    evidence={
                        "anchors": anchors,
                        "content_sha": sha,
                        "main_sha": resolver.main_sha,
                    },
                    payload={
                        "base_sha": sha,
                        "main_sha": resolver.main_sha,
                        "ops": ops,
                        "not_checked": unchecked,
                        "matches_capped": len(matches) > ANCHOR_MATCH_CAP,
                        "match_cap": ANCHOR_MATCH_CAP,
                    },
                )
            )
        if len(out) >= limit:
            nxt = rid
            break
    if next_cursors is not None:
        next_cursors[key] = nxt
    return out


# The reconsolidate skill names the active log and the archive parent.
_CONSOLIDATION_LOG_ROOTS = (474383, 489908)


def _memory_bodies(
    store: Store, ids: list[int], *, exclude_subtrees: tuple[int, ...] = ()
) -> list[tuple[int, str, str]]:
    """Live body text and target SHA in one snapshot, excluding DREAMs.

    Joining chunks in body order makes spans independent of chunk boundaries.
    DREAMs remain in the duplicate/merge lane only.
    """
    if not ids:
        return []
    with store.pool.connection() as conn:
        rows = conn.execute(
            "WITH RECURSIVE excluded(ref_id) AS ("
            "SELECT ref_id FROM refs WHERE ref_id = ANY(%s) AND kind = 'memory' "
            "UNION SELECT r.ref_id FROM excluded e "
            "JOIN links l ON l.dst_ref_id = e.ref_id AND l.relation = 'part-of' "
            "JOIN refs r ON r.ref_id = l.src_ref_id AND r.kind = 'memory') "
            "SELECT r.ref_id, coalesce((SELECT string_agg(c.text, E'\\n' "
            "ORDER BY c.ord, c.chunk_id) FROM chunks c WHERE c.ref_id = r.ref_id "
            "AND c.chunk_kind = 'memory_body' AND c.ord >= 0 "
            "AND c.retired_at IS NULL), ''), precis_target_sha('ref', r.ref_id) "
            "FROM refs r WHERE r.ref_id = ANY(%s) AND r.kind = 'memory' "
            "AND NOT EXISTS (SELECT 1 FROM excluded e WHERE e.ref_id = r.ref_id) "
            "AND r.retired_at IS NULL AND NOT EXISTS ("
            "SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
            "WHERE rt.ref_id = r.ref_id AND t.namespace = 'DREAM') "
            "ORDER BY r.ref_id",
            (list(exclude_subtrees), ids),
        ).fetchall()
    return [(int(rid), str(body), str(sha)) for rid, body, sha in rows]


def _live_meta_successor(
    store: Store, conn: Connection[Any], ref_id: int
) -> str | None:
    """Reuse tombstone reads' conversion-aware resolver, excluding chunk targets."""
    # The shared resolver counts the origin too; retain 16 successor hops.
    address = store.follow_supersede_address(
        ref_id, conn=conn, _cap=SUCCESSOR_MAX_HOPS + 1
    )
    if address is None:
        return None
    if address.startswith("md:") and "~" in address:
        return address
    if address.startswith("python:") and ("::" in address or "/" in address):
        return address
    parsed = parse_handle(address)
    return address if parsed is not None and not parsed[1] else None


def _retired_mentions(store: Store, tokens: set[str]) -> dict[str, dict[str, Any]]:
    """Join decoded record/chunk handles to retired refs, never mention edges.

    A chunk handle (pcN, etc.) joins through its owning ref. A successor
    replaces only a record handle: moving to a new paper does not identify
    the corresponding chunk in that paper.
    """
    decoded = {
        token: parsed
        for token in sorted(tokens)
        if (parsed := parse_handle(token)) is not None
        and parsed[2] <= 9223372036854775807
    }
    if not decoded:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "WITH mentioned AS ("
            "SELECT r.ref_id, r.kind, false AS is_chunk, r.ref_id AS pk "
            "FROM refs r WHERE r.ref_id = ANY(%s) UNION ALL "
            "SELECT r.ref_id, r.kind, true, c.chunk_id FROM chunks c "
            "JOIN refs r USING (ref_id) WHERE c.chunk_id = ANY(%s)) "
            "SELECT m.kind, m.is_chunk, m.pk, r.ref_id, r.retired_at, "
            "r.meta->>'superseded_by', s.ref_id, s.kind, s.title, r.title, "
            "r.meta->'garden_merge'->>'winner', "
            "EXISTS (SELECT 1 FROM links le WHERE le.dst_ref_id = r.ref_id "
            "AND le.relation = 'supersedes') "
            "FROM mentioned m JOIN refs r USING (ref_id) "
            "LEFT JOIN LATERAL (SELECT live.ref_id, live.kind, live.title "
            "FROM links l "
            "JOIN refs live ON live.ref_id = l.src_ref_id "
            "WHERE l.dst_ref_id = r.ref_id AND l.relation = 'supersedes' "
            "AND live.retired_at IS NULL ORDER BY live.ref_id LIMIT 1) s ON true "
            "WHERE r.retired_at IS NOT NULL",
            (
                [pk for _, chunk, pk in decoded.values() if not chunk],
                [pk for _, chunk, pk in decoded.values() if chunk],
            ),
        ).fetchall()
        # Resolve each distinct tombstone once; never suggest a retired ref.
        successors = {
            rid: _live_meta_successor(store, conn, rid)
            for rid in {int(row[3]) for row in rows if row[5]}
        }
    by_address = {}
    for (
        kind,
        chunk,
        pk,
        rid,
        retired,
        raw,
        sid,
        skind,
        stitle,
        rtitle,
        winner,
        edge_supersede,
    ) in rows:
        successor = successors.get(int(rid))
        if successor is None and sid is not None:
            successor = try_format(str(skind), int(sid))
        duplicate = _duplicate_successor(
            successor, merge_winner=winner, sid=sid, rtitle=rtitle, stitle=stitle
        )
        by_address[(kind, bool(chunk), int(pk))] = {
            "retired_ref": try_format(str(kind), int(rid)),
            "retired_at": retired.isoformat(),
            "successor": successor,
            # A supersede pointer exists even when its chain does not resolve
            # to a live ref — a tombstone, a merge winner, or an inbound
            # ``supersedes`` edge whose source may itself have retired:
            # a broken chain, not an outright close.
            "superseded": raw is not None or edge_supersede or winner is not None,
            "chunk": bool(chunk),
            "duplicate_successor": duplicate,
        }
    return {
        token: by_address[address]
        for token, address in decoded.items()
        if address in by_address
    }


def _duplicate_successor(
    successor: str | None,
    *,
    merge_winner: Any,
    sid: Any,
    rtitle: Any,
    stitle: Any,
) -> str | None:
    """Whether a mention's resolved successor is a duplicate of the retired
    ref — the one fate whose handle swap needs no model judgment (gr564554):

    - ``"merge"``: the tombstone's ``meta.garden_merge`` names the merge
      winner and the resolved successor *is* that winner, so the merge
      folded the node into the successor and the handle swap cannot change
      the referent. A redirect chain that walked past the winner — the
      winner itself later retired, superseded into different content —
      breaks that identity: the verdict is ``None`` and the mention stays
      with the evaluator (td627131).
    - ``"same_title"``: the resolved successor is exactly the live ref whose
      inbound ``supersedes`` edge claims the replacement, and both titles
      normalise equal — the restated claim is the same node. An
      agent-written supersede to *different* content returns ``None`` and
      stays with the evaluator.
    """
    if successor is None:
        return None
    parsed = parse_handle(successor)
    if merge_winner is not None:
        try:
            winner_id = int(merge_winner)
        except (TypeError, ValueError):
            return None
        if parsed is not None and not parsed[1] and parsed[2] == winner_id:
            return "merge"
        return None
    retired_title = normalize_name(str(rtitle or ""))
    if (
        sid is not None
        and parsed is not None
        and not parsed[1]
        and int(parsed[2]) == int(sid)
        and retired_title
        and retired_title == normalize_name(str(stitle or ""))
    ):
        return "same_title"
    return None


#: Past-tense completed-action phrasing right before a handle: the clause
#: records that the node was closed/fixed/resolved, so a retired target
#: with no successor is the expected end state, not a dangling reference.
#: The verb must head a clause — sentence start, or a coordinator/relative
#: opening a new clause — with only subjects, auxiliaries and adverbs
#: between the boundary and the verb ("we fixed", "which closed", "and
#: then resolved"). A subordinator ahead of the lead ("if we fixed",
#: "whether that closed"), negation ("never fixed") and attributive use
#: ("the closed gr1") keep the mention a live reference.
_COMPLETED_ACTION_BEFORE = re.compile(
    r"(?:[.;:!?\n]\s*|\b(?P<lead>which|that|and|but|then|so)\s+)"
    r"(?P<mid>(?:(?:which|that|and|but|then|so|also|"
    r"we|i|he|she|it|this|they|now|already|since|finally|later|just|"
    r"has|have|had|was|were|been)\s+)*)"
    r"(?:closed|fixed|resolved)\s+[\[`(]?$",
    re.IGNORECASE,
)

#: Subordinators that make a "that/which <verb>" clause conditional or
#: temporal instead of recording the action. Checked against the word
#: right before a mid-clause ``which``/``that`` lead (gr775677).
_SUBORDINATORS = frozenset(
    {
        "if",
        "when",
        "whenever",
        "while",
        "until",
        "unless",
        "whether",
        "once",
        "before",
        "after",
        "because",
        "since",
        "as",
        "though",
        "although",
        "provided",
        "providing",
        "assuming",
        "supposing",
        "given",
    }
)

#: Words that can head a clause's subject in the mid-clause filler, and
#: auxiliaries that precede the subject only in inverted order. "Have we
#: fixed" and "had it closed" are a question or a conditional, never a
#: record of the action (gr775677 review).
_SUBJECT_WORDS = frozenset(
    {"we", "i", "he", "she", "it", "this", "they", "which", "that"}
)
_AUX_WORDS = frozenset({"has", "have", "had", "was", "were", "been"})

#: These subordinators can leave a closure uncertain across coordination
#: ("if we checked and fixed") or a comma ("if it broke, then we fixed").
#: Factual subordinators such as "because" and "after" can record the
#: action, so they are excluded here (gr775677 review).
_SCOPING_SUBORDINATORS = frozenset(
    {
        "if",
        "whether",
        "unless",
        "until",
        "provided",
        "providing",
        "assuming",
        "supposing",
        "given",
    }
)


def _is_completed_action_mention(
    body: str, start: int, end: int, info: dict[str, Any]
) -> bool:
    """Recognize a declarative closure of a retired node with no successor."""
    if info.get("successor") is not None or info.get("superseded"):
        return False
    lo = max(0, start - 48)
    head = ("\n" if lo == 0 else "") + body[lo:start]
    match = _COMPLETED_ACTION_BEFORE.search(head)
    if match is None:
        return False
    terminator = re.compile(r"[.!?\n]").search(body, end)
    if terminator is not None and terminator.group() == "?":
        return False
    mid = match.group("mid").lower().split()
    subject = next((i for i, tok in enumerate(mid) if tok in _SUBJECT_WORDS), None)
    aux = next((i for i, tok in enumerate(mid) if tok in _AUX_WORDS), None)
    if subject is not None and aux is not None and aux < subject:
        return False
    lead = match.group("lead")
    if lead is None:
        return True
    lead = lead.lower()
    prefix = body[: lo + match.start("lead") - int(lo == 0)]
    if lead in {"which", "that"}:
        word = re.search(r"[A-Za-z]+$", prefix.rstrip())
        if word is not None and word.group().lower() in _SUBORDINATORS:
            return False
    boundary = max(prefix.rfind(c) for c in ".;:!?\n")
    tail = prefix[boundary + 1 :].lower()
    return _SCOPING_SUBORDINATORS.isdisjoint(re.findall(r"[a-z]+", tail))


_CHECKED_OBJECT = r"\[?`?[a-z]+[0-9]+`?\]?(?:[ \t]+[a-z][a-z-]*)*?"
_DATED_CHECK = re.compile(
    r"(?:^|\()\s*(?:(?:\[?\d{4}-\d{2}-\d{2}\]?)[ \t:—–-]+)?"
    r"(?:we\s+|i\s+)?(?:checked|verified)[ \t]+"
    rf"(?P<objects>{_CHECKED_OBJECT}(?:[ \t]+and[ \t]+{_CHECKED_OBJECT})?)"
    r"[ \t]+[—–-][ \t]+\S",
    re.IGNORECASE,
)
_CHECK_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_CHECK_SENTENCE_END = re.compile(r"[.!?\n]")


def _is_dated_check_mention(
    body: str, start: int, end: int, info: dict[str, Any]
) -> bool:
    """Keep an explicit record of a check that predates retirement."""
    if info["successor"] is None:
        return False
    lo = max(body.rfind(char, 0, start) for char in ".!?\n") + 1
    stop = _CHECK_SENTENCE_END.search(body, end)
    if stop is not None and stop.group() == "?":
        return False
    sentence = body[lo : stop.start() if stop else len(body)]
    for check in _DATED_CHECK.finditer(sentence):
        first, last = check.span("objects")
        if first <= start - lo and end - lo <= last:
            lead = sentence[: check.start()]
            if not _SCOPING_SUBORDINATORS.isdisjoint(
                re.findall(r"[a-z]+", lead.lower())
            ):
                return False
            dated = _CHECK_DATE.search(sentence)
            if dated is None:
                return False
            try:
                checked_on = date.fromisoformat(dated.group())
            except ValueError:
                return False
            retired_on = (
                datetime.fromisoformat(info["retired_at"]).astimezone(UTC).date()
            )
            return checked_on < retired_on
    return False


def dangling_mention_candidates(
    store: Store,
    *,
    scan_cap: int = 2000,
    limit: int = 50,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
) -> list[GardenCandidate]:
    """Propose anchored rewrites of retired handles in live memory bodies.

    The consolidation log and its archive record point-in-time actions.
    Their handles remain as written when the referenced nodes retire. So do
    inline clause-leading completed actions ("which closed gr123", "we
    fixed me456") whose retired target has no successor — a closed-outright
    gripe has none by design (gr775677). Conditional ("if we fixed",
    "if we checked and we fixed"), interrogative ("we fixed gr1?"), negated
    ("never fixed") and attributive ("the closed gr1") phrasing still
    flags, as does a target whose supersede pointer never resolved
    to a live ref — a broken chain, not an outright close.
    Dated checks with an explicit outcome keep the handles checked before
    retirement even when a live successor exists (gr786816).

    One proposal per memory carries at most ``MENTION_MATCH_CAP`` matching
    spans (zero-based, end exclusive), with ``matches_capped`` in its payload
    when more remain. Missing successors leave ``text=None`` for the evaluator;
    this is not a deletion instruction. Even a supplied successor needs
    semantic review — except a verified ``duplicate_successor`` mention
    (``"merge"``/``"same_title"``; see :func:`_duplicate_successor`), whose
    bare handle swap the consumer applies with no model call (gr564554).
    The token scan is narrower than the shared mention grammar
    (:func:`_reference_handle_matches`, gr761704): short handles need a
    complete reference address, so GPIO pin names such as ``PA3`` do
    not re-flag retired ``pa3`` every pass.
    No write/apply path is invoked here. The dispatcher
    supplies the same deadline as every other wide scan.
    """
    from precis.content import stood_down

    if message := stood_down("memory", "dangling mention candidates"):
        import logging

        logging.getLogger(__name__).info(message)
        return []

    if limit <= 0 or scan_cap <= 0:
        return []
    key = "dangling_mention:memory"
    window, nxt = _scan_window(
        store, "memory", after=(cursors or {}).get(key, 0), size=scan_cap
    )
    bodies = _memory_bodies(store, window, exclude_subtrees=_CONSOLIDATION_LOG_ROOTS)
    matches = {rid: _reference_handle_matches(body) for rid, body, _ in bodies}
    retired = _retired_mentions(
        store, {m.group() for spans in matches.values() for m in spans}
    )
    out: list[GardenCandidate] = []
    for rid, body, sha in bodies:
        evidence = []
        ops: list[dict[str, Any]] = []
        capped = False
        for match in matches[rid]:
            info = retired.get(match.group())
            if (
                info is None
                or _is_completed_action_mention(body, match.start(), match.end(), info)
                or _is_dated_check_mention(body, match.start(), match.end(), info)
            ):
                continue
            if len(ops) >= MENTION_MATCH_CAP:
                capped = True
                break
            span = [match.start(), match.end()]
            evidence.append(
                {
                    "handle": match.group(),
                    "span": span,
                    "context": body[max(0, match.start() - 300) : match.end() + 300],
                    # ``superseded`` is detector-internal: apply compares
                    # fresh evidence exactly, so emitting it would stale
                    # pending proposals written before the flag existed.
                    **{k: v for k, v in info.items() if k != "superseded"},
                }
            )
            ops.append(
                {
                    "find": match.group(),
                    "text": None if info["chunk"] else info["successor"],
                    "span": span,
                    "successor": info["successor"],
                }
            )
        if ops:
            out.append(
                GardenCandidate(
                    detector="dangling_mention",
                    action="rewrite",
                    target_kind="ref",
                    target_id=rid,
                    title=f"me{rid} mentions retired handles",
                    evidence={
                        "mentions": evidence,
                        "content_sha": sha,
                        "supporting_shas": _memory_supporting_shas(
                            store,
                            [
                                info["successor"]
                                for info in evidence
                                if info["successor"]
                            ],
                        ),
                    },
                    payload={
                        "base_sha": sha,
                        "ops": ops,
                        "matches_capped": capped,
                        "match_cap": MENTION_MATCH_CAP,
                    },
                )
            )
        if len(out) >= limit:
            # Never skip later candidates merely because the output filled.
            nxt = rid
            break
    if next_cursors is not None:
        next_cursors[key] = nxt
    return out


def _memory_supporting_shas(store: Store, handles: list[str]) -> dict[str, str]:
    """Pin supporting content before review, including an explicit empty map.

    Apply compares fresh detector evidence under dependency locks. A missing
    map on an older proposal therefore fails closed instead of claiming that
    its reviewer saw the supporting content that exists now.
    """
    ids = {
        handle: parsed[2]
        for handle in handles
        if (parsed := parse_handle(handle)) is not None and not parsed[1]
    }
    shas = _ref_shas(store, list(ids.values()))
    return {handle: shas[rid] for handle, rid in ids.items() if rid in shas}


def _thread_bodies(store: Store, ids: list[int]) -> list[tuple[int, str, str]]:
    """Thread-tagged bodies, including children; section hubs stay protected."""
    if not ids:
        return []
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT rt.ref_id FROM ref_tags rt JOIN tags t USING (tag_id) "
            "WHERE rt.ref_id = ANY(%s) AND t.namespace = 'OPEN' AND t.value = %s "
            "AND NOT EXISTS (SELECT 1 FROM ref_tags ix JOIN tags it USING (tag_id) "
            "WHERE ix.ref_id = rt.ref_id AND it.namespace = 'OPEN' AND it.value = %s)",
            (ids, THREADS_TAG, INDEX_TAG),
        ).fetchall()
    return _memory_bodies(store, [int(row[0]) for row in rows])


def _terminal_thread_work(store: Store, lefts: list[str]) -> dict[str, str]:
    """Terminal todo/gripe handles in Left lines, with kind-checked ids."""
    ids = set()
    for left in lefts:
        for match in _MEMORY_HANDLE.finditer(left):
            parsed = parse_handle(match.group())
            if (
                parsed is not None
                and parsed[0] in {"todo", "gripe"}
                and not parsed[1]
                and parsed[2] <= 9223372036854775807
            ):
                ids.add(parsed[2])
    if not ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT r.ref_id, r.kind, t.value FROM refs r "
            "JOIN ref_tags rt USING (ref_id) JOIN tags t USING (tag_id) "
            "WHERE r.ref_id = ANY(%s) AND t.namespace = 'STATUS' "
            "AND ((r.kind = 'todo' AND t.value = ANY(%s)) "
            "OR (r.kind = 'gripe' AND t.value IN ('done', 'wontfix'))) "
            "ORDER BY r.ref_id, t.value",
            (sorted(ids), sorted(TERMINAL_TODO_STATUSES)),
        ).fetchall()
    return {str(try_format(kind, int(rid))): str(status) for rid, kind, status in rows}


def _closed_left_handles(left: str, terminals: dict[str, str]) -> dict[str, str]:
    """Only handles actually named on this node's Left line."""
    return {
        token: terminals[token]
        for match in _MEMORY_HANDLE.finditer(left)
        if (token := match.group().lower()) in terminals
    }


def _left_commit_tokens(left: str) -> list[str]:
    """Commit-shaped tokens on a Left line, first occurrence order.

    Reuses the anchor grammar so handle-shaped words (``me123``) and pure
    digit ids never masquerade as shas.
    """
    seen: set[str] = set()
    out: list[str] = []
    for match in _MEMORY_ANCHOR.finditer(left):
        token = match.group("commit")
        if token and token.lower() not in seen:
            seen.add(token.lower())
            out.append(token)
    return out


def _current_thread_ancestor(
    store: Store,
    ref_id: int,
    *,
    left_is_stale: Callable[[str], bool] | None = None,
) -> tuple[int, str, str] | None:
    """Nearest live part-of ancestor with a nonempty, unfinished Left line.

    Breadth-first traversal crosses untagged intermediate nodes and skips
    malformed/closed thread ancestors; ``left_is_stale`` additionally
    excludes ancestors whose Left names landed work (a sha on
    ``origin/prod``). A visited set handles cycles; equal distance ties use
    ref id for deterministic proposals. Deadline ownership stays with
    run_detectors, including every query in this traversal.
    """
    seen = {ref_id}
    frontier = [ref_id]
    while frontier:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT p.ref_id FROM links l JOIN refs p "
                "ON p.ref_id = l.dst_ref_id WHERE l.src_ref_id = ANY(%s) "
                "AND l.relation = 'part-of' AND p.retired_at IS NULL "
                "ORDER BY p.ref_id",
                (frontier,),
            ).fetchall()
        frontier = [int(row[0]) for row in rows if int(row[0]) not in seen]
        seen.update(frontier)
        bodies = _thread_bodies(store, frontier)
        lefts = {rid: first_left(body) for rid, body, _ in bodies}
        terminals = _terminal_thread_work(
            store, [left for left in lefts.values() if left]
        )
        for rid, _body, sha in bodies:
            left = lefts[rid]
            if (
                left
                and not left_is_done(left)
                and not _closed_left_handles(left, terminals)
                and not (left_is_stale is not None and left_is_stale(left))
            ):
                return rid, left, sha
    return None


def thread_shape_candidates(
    store: Store,
    *,
    scan_cap: int = 2000,
    limit: int = 50,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
) -> list[GardenCandidate]:
    """Propose superseding malformed/stale thread snapshots, else retirement.

    Left grammar is shared with the daily sweep. Terminal todo/gripe STATUS
    is DB evidence. A commit sha on a Left line names landed work when
    :class:`ProdAncestry` confirms it as an ancestor of ``origin/prod`` in
    the configured main checkout (a sha on main alone is still live work).
    When the main root or the prod ref is unavailable every sha verdict
    stays unknown: such a node is not flagged for that reason and the
    evidence keeps ``sha_on_prod: not_checked``. Preservation is a review
    requirement in the payload, not an edit here.
    """
    from precis.content import stood_down

    if message := stood_down("memory", "thread shape candidates"):
        import logging

        logging.getLogger(__name__).info(message)
        return []

    if limit <= 0 or scan_cap <= 0:
        return []
    key = "thread_shape:memory"
    window, nxt = _scan_window(
        store, "memory", after=(cursors or {}).get(key, 0), size=scan_cap
    )
    bodies = _thread_bodies(store, window)
    lefts = {rid: first_left(body) for rid, body, _ in bodies}
    terminals = _terminal_thread_work(store, [left for left in lefts.values() if left])
    out: list[GardenCandidate] = []
    ancestry: ProdAncestry | None = None

    def landed_left_tokens(text: str) -> list[str]:
        """Left-line commit tokens confirmed as ancestors of ``origin/prod``."""
        nonlocal ancestry
        out: list[str] = []
        for token in _left_commit_tokens(text)[:THREAD_COMMIT_CHECK_CAP]:
            if ancestry is None:
                ancestry = ProdAncestry()
            if ancestry.is_deployed(token):
                out.append(token.lower())
        return out

    for rid, body, sha in bodies:
        left = lefts[rid]
        closed = _closed_left_handles(left or "", terminals)
        landed = (
            {}
            if left is None or closed
            else {token: True for token in landed_left_tokens(left)}
        )
        if left is not None and not closed and not landed:
            continue
        ancestor = _current_thread_ancestor(
            store, rid, left_is_stale=lambda text: bool(landed_left_tokens(text))
        )
        successor = ancestor[0] if ancestor else None
        shas = {str(rid): sha}
        if ancestor:
            shas[str(ancestor[0])] = ancestor[2]
        reason = (
            "missing_left"
            if left is None
            else ("terminal_work" if closed else "landed_sha")
        )
        title_tail = {
            "missing_left": "no Left: line",
            "terminal_work": "closed Left: work",
            "landed_sha": "landed Left: sha",
        }[reason]
        out.append(
            GardenCandidate(
                detector="thread_shape",
                action="supersede" if ancestor else "retire",
                target_kind="ref",
                target_id=rid,
                other_id=successor,
                title=f"me{rid} has {title_tail}",
                evidence={
                    "reason": reason,
                    "left": left,
                    "terminal_work": closed,
                    "landed_shas": landed,
                    "prod_ref": ancestry.prod_ref if ancestry is not None else None,
                    "supporting_shas": {
                        **_memory_supporting_shas(store, list(closed)),
                        **({f"me{ancestor[0]}": ancestor[2]} if ancestor else {}),
                    },
                    "content_sha": sha,
                    "ancestor_left": ancestor[1] if ancestor else None,
                    "sha_on_prod": (
                        "checked"
                        if ancestry is not None and ancestry.prod_ref
                        else "not_checked"
                    ),
                },
                payload={
                    "base_sha": sha,
                    "shas": shas,
                    "successor": f"me{successor}" if successor else None,
                    "requires_compaction": True,
                    "preserve": {
                        "target": successor,
                        "section": "Earlier" if successor else None,
                        "instruction": (
                            "Fold still-needed figures into the ancestor's Earlier: line "
                            "before superseding; never discard still-true facts."
                            if successor
                            else "Review and preserve still-needed facts before retirement."
                        ),
                    },
                },
            )
        )
        if len(out) >= limit:
            nxt = rid
            break
    if next_cursors is not None:
        next_cursors[key] = nxt
    return out


MEMORY_REVIEW_MATCH_CAP = 20
_REVIEW_REASONS = ("expired", "never_reviewed", "sha_changed", "version_bumped", "aged")
_DATE = re.compile(
    r"\b(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{4}|"
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|"
    r"Dec(?:ember)?)\s+\d{1,2},?\s+\d{4}|"
    r"\d{1,2}\s+(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|"
    r"Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|"
    r"Nov(?:ember)?|Dec(?:ember)?)\s+\d{4})(?!\d)",
    re.IGNORECASE,
)
_ABSENCE = re.compile(
    r"\b(?:no\s+[`*_\"']*\w+|none|not\s+yet|does\s+not\s+exist)\b", re.I
)
_ABSENCE_WORDS = frozenset({"none", "not", "yet", "does", "exist", "exists"})
_PATH_TITLE = re.compile(
    r"(?:^|\s)(?:[~./\\]|[A-Za-z]:[\\/])?"
    r"[\w.~-]+(?:[/\\][\w.~-]+)+(?:::[\w.]+|#[\w-]+)?|^\S+\.(?:md|py|sh|json|ya?ml|txt)$"
)


def _review_date(raw: Any) -> datetime | None:
    """Parse metadata/stamp dates without turning malformed input into a finding."""
    if not isinstance(raw, (str, datetime)):
        return None
    try:
        value = datetime.fromisoformat(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class _ReviewMemory:
    ref_id: int
    title: str
    body: str
    sha: str
    meta: dict[str, Any]
    sections: frozenset[str]
    updated_at: datetime
    review: dict[str, Any] | None
    confidence: str


def _memory_review_rows(store: Store, ids: list[int]) -> list[_ReviewMemory]:
    """Read content, tags and best kg-review stamp in one DB snapshot.

    Prefer a stamp for the current SHA and checklist over a later stale
    stamp. The ledger has no versioned writer yet: an unversioned stamp
    remains evidence of a review, but cannot close this checklist version.
    """
    from precis.graph.garden.proposer import MEMORY_PROMPT_VERSION

    if not ids:
        return []
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT r.ref_id, r.title, coalesce((SELECT string_agg(c.text, E'\\n' "
            "ORDER BY c.ord, c.chunk_id) FROM chunks c WHERE c.ref_id = r.ref_id "
            "AND c.chunk_kind = 'memory_body' AND c.ord >= 0 "
            "AND c.retired_at IS NULL), ''), precis_target_sha('ref', r.ref_id), "
            "r.meta, ARRAY(SELECT substring(t.value FROM 9) "
            "FROM ref_tags rt JOIN tags t USING (tag_id) "
            "WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN' "
            "AND starts_with(t.value, 'section:')), "
            "r.updated_at, stamp.act, r.trust_confidence "
            "FROM refs r LEFT JOIN LATERAL ("
            "SELECT a AS act FROM revisions rev "
            "CROSS JOIN LATERAL jsonb_array_elements(rev.trust_acts) a "
            "WHERE rev.target_kind = 'ref' AND rev.target_id = r.ref_id "
            "AND a->>'action' = 'consider' "
            "AND a->'payload'->'kg_review'->>'verdict' IN ('ok', 'fixed') "
            "ORDER BY (a->>'expected_sha' = precis_target_sha('ref', r.ref_id)) "
            "DESC NULLS LAST, (a->'payload'->>'prompt_version' = %s) DESC NULLS LAST, "
            "a->'payload'->'kg_review'->>'date' DESC NULLS LAST, "
            "rev.revision_id DESC LIMIT 1) stamp ON true "
            "WHERE r.ref_id = ANY(%s) AND r.kind = 'memory' "
            "AND r.retired_at IS NULL AND NOT EXISTS ("
            "SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
            "WHERE rt.ref_id = r.ref_id AND t.namespace = 'DREAM') ORDER BY r.ref_id",
            (MEMORY_PROMPT_VERSION, ids),
        ).fetchall()
    return [
        _ReviewMemory(
            int(rid),
            title,
            body,
            sha,
            meta,
            frozenset(sections),
            updated,
            review,
            confidence,
        )
        for rid, title, body, sha, meta, sections, updated, review, confidence in rows
    ]


def _review_due_candidate(row: _ReviewMemory, now: datetime) -> GardenCandidate | None:
    from precis.graph.garden.proposer import MEMORY_PROMPT_VERSION

    shape, _days = memory_expiry_shape(row.title, row.sections)
    unchecked: list[str] = []
    expires, _expiry_source = effective_expiry(
        row.title, row.sections, row.meta, row.updated_at
    )
    if "expires" in row.meta and row.meta["expires"] is not None and expires is None:
        unchecked.append("meta.expires")
    review_by = _review_date(row.meta.get("review_by"))
    if row.meta.get("review_by") is not None and review_by is None:
        unchecked.append("meta.review_by")
    review = row.review
    payload: dict[str, Any] = review.get("payload", {}) if review else {}
    reviewed_at = _review_date(payload.get("kg_review", {}).get("date"))
    age_days = (
        30
        if row.sections & {"reference", "gotchas"}
        else 60
        if "runbooks" in row.sections
        else None
    )
    if row.sections & {"threads", "workflow", "rulings"}:
        age_days = None
    if expires is not None and expires <= now:
        reason = "expired"
    elif review is None:
        reason = "never_reviewed"
    elif review.get("expected_sha") != row.sha:
        reason = "sha_changed"
    elif row.confidence != "considered":
        # A demote invalidates the review without changing content. Treat it
        # as missing a usable review, retaining the historical stamp and
        # explicit invalidation state in the evidence.
        reason = "never_reviewed"
    elif payload.get("prompt_version") != MEMORY_PROMPT_VERSION:
        reason = "version_bumped"
    elif reviewed_at is None:
        # A malformed stamp is not a current review. Do not claim it aged.
        reason = "never_reviewed"
        unchecked.append("kg_review.date")
    elif (
        row.sections & {"workflow", "rulings"}
        and review_by is not None
        and reviewed_at < review_by <= now
    ) or (age_days is not None and reviewed_at + timedelta(days=age_days) <= now):
        reason = "aged"
    else:
        return None
    suggested = (
        "After verifying the incident, condense it to a dated cause, verified fix "
        "and open uncertainty; never invent a fix."
        if shape == "incident"
        else "Review current truth; preserve still-needed facts before proposing "
        "retirement, or re-arm expiry when this is still live state."
    )
    return GardenCandidate(
        detector="review_due",
        action="rewrite",
        target_kind="ref",
        target_id=row.ref_id,
        title=f"me{row.ref_id} is due for memory review ({reason})",
        evidence={
            "reason": reason,
            "shape": shape,
            "content_sha": row.sha,
            "expires": expires.isoformat() if expires else None,
            "expiry_source": "meta.expires" if "expires" in row.meta else "shape",
            "review_by": review_by.isoformat() if review_by else None,
            "reviewed_at": reviewed_at.isoformat() if reviewed_at else None,
            "review_sha": review.get("expected_sha") if review else None,
            "review_prompt_version": payload.get("prompt_version"),
            "review_state": "invalidated"
            if review and row.confidence != "considered"
            else "recorded"
            if review
            else "missing",
            "prompt_version": MEMORY_PROMPT_VERSION,
            "checked_at": now.isoformat(),
        },
        payload={
            "base_sha": row.sha,
            "suggested_action": suggested,
            "not_checked": [*unchecked, "current_truth"],
            "requires_compaction": reason == "expired",
            "match_cap": MEMORY_REVIEW_MATCH_CAP,
            "matches_capped": False,
        },
    )


def review_due_candidates(
    store: Store,
    *,
    scan_cap: int = 2000,
    limit: int = 50,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
    now: datetime | None = None,
) -> list[GardenCandidate]:
    """Review debt, ordered expired/never/SHA/version/age, without writes.

    A priority cursor sweeps each reason before the next; the ref cursor
    resumes within that priority. Sorting a ref window then advancing to
    the largest emitted ID would silently skip lower-priority, lower-ID
    memories when limit fills. At most scan_cap IDs are inspected across
    all priorities in a call; a full sweep resets both cursors. As with
    the other memory detectors, run_detectors supplies the deadline.
    Expiry is computed here only: no put acknowledgement or meta write.
    """
    from precis.content import stood_down

    if message := stood_down("memory", "review due candidates"):
        import logging

        logging.getLogger(__name__).info(message)
        return []

    if limit <= 0 or scan_cap <= 0:
        return []
    key, priority_key = "review_due:memory", "review_due:priority"
    saved: dict[str, int] = cursors or {}
    after = saved.get(key, 0)
    priority = saved.get(priority_key, 0) % len(_REVIEW_REASONS)
    remaining = scan_cap
    checked_at = now or datetime.now(UTC)
    out: list[GardenCandidate] = []
    while remaining > 0:
        window, nxt = _scan_window(store, "memory", after=after, size=remaining)
        remaining -= len(window)
        for row in _memory_review_rows(store, window):
            candidate = _review_due_candidate(row, checked_at)
            if (
                candidate is None
                or candidate.evidence["reason"] != _REVIEW_REASONS[priority]
            ):
                continue
            out.append(candidate)
            if len(out) >= limit:
                nxt = row.ref_id
                break
        after = nxt
        if len(out) >= limit or nxt:
            break
        priority += 1
        if priority == len(_REVIEW_REASONS):
            priority = 0
            break
    if next_cursors is not None:
        next_cursors[key] = after
        next_cursors[priority_key] = priority
    return out


def title_shape_candidates(
    store: Store,
    *,
    scan_cap: int = 2000,
    limit: int = 50,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
) -> list[GardenCandidate]:
    """Bounded title smells, pinned to the same snapshot as the target SHA.

    Four possible reasons bound each candidate; title-only evidence does
    not authorize inventing the body's conclusion. Dispatcher deadline.
    """
    from precis.content import stood_down

    if message := stood_down("memory", "title shape candidates"):
        import logging

        logging.getLogger(__name__).info(message)
        return []

    if limit <= 0 or scan_cap <= 0:
        return []
    key = "title_shape:memory"
    window, nxt = _scan_window(
        store, "memory", after=(cursors or {}).get(key, 0), size=scan_cap
    )
    out: list[GardenCandidate] = []
    for row in _memory_review_rows(store, window):
        reasons: list[str] = []
        if re.fullmatch(r"[a-z0-9_]+", row.title):
            reasons.append("slug")
        if _PATH_TITLE.fullmatch(row.title.strip("` ")):
            reasons.append("path_like")
        if len(row.title.split()) > 16:
            reasons.append("too_many_words")
        if "threads" in row.sections and (
            _DATE.search(row.title) or CAMPAIGN_RANGE_TITLE.search(row.title)
        ):
            reasons.append("dated_snapshot")
        if not reasons:
            continue
        out.append(
            GardenCandidate(
                detector="title_shape",
                action="rewrite",
                target_kind="ref",
                target_id=row.ref_id,
                title=f"me{row.ref_id} has a title-shape smell",
                evidence={
                    "title": row.title,
                    "reasons": reasons,
                    "content_sha": row.sha,
                },
                payload={
                    "base_sha": row.sha,
                    "new_title": None,
                    "match_cap": 4,
                    "matches_capped": False,
                },
            )
        )
        if len(out) >= limit:
            nxt = row.ref_id
            break
    if next_cursors is not None:
        next_cursors[key] = nxt
    return out


def negative_undated_candidates(
    store: Store,
    *,
    scan_cap: int = 2000,
    limit: int = 50,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
) -> list[GardenCandidate]:
    """Absence claims without a date on that line; not proof of falsity.

    The grep brief is a deterministic content-word proxy for the line's
    nouns, not a semantic parser or a claimed repo search. Dispatcher
    deadline and a per-body match cap bound the evidence.
    """
    from precis.content import stood_down

    if message := stood_down("memory", "negative undated candidates"):
        import logging

        logging.getLogger(__name__).info(message)
        return []

    if limit <= 0 or scan_cap <= 0:
        return []
    key = "negative_undated:memory"
    window, nxt = _scan_window(
        store, "memory", after=(cursors or {}).get(key, 0), size=scan_cap
    )
    out: list[GardenCandidate] = []
    for rid, body, sha in _memory_bodies(store, window):
        lines: list[dict[str, Any]] = []
        offset = 0
        capped = False
        for number, raw in enumerate(body.splitlines(keepends=True), 1):
            line = raw.rstrip("\r\n")
            start = offset
            offset += len(raw)
            if not _ABSENCE.search(line) or _DATE.search(line):
                continue
            if len(lines) == MEMORY_REVIEW_MATCH_CAP:
                capped = True
                break
            lines.append(
                {
                    "line": line,
                    "line_number": number,
                    "span": [start, start + len(line)],
                    "grep_brief": sorted(content_words(line) - _ABSENCE_WORDS),
                }
            )
        if not lines:
            continue
        out.append(
            GardenCandidate(
                detector="negative_undated",
                action="rewrite",
                target_kind="ref",
                target_id=rid,
                title=f"me{rid} asserts absence without a line date",
                evidence={"lines": lines, "content_sha": sha},
                payload={
                    "base_sha": sha,
                    "not_checked": ["absence_claims"],
                    "match_cap": MEMORY_REVIEW_MATCH_CAP,
                    "matches_capped": capped,
                },
            )
        )
        if len(out) >= limit:
            nxt = rid
            break
    if next_cursors is not None:
        next_cursors[key] = nxt
    return out


#: Bound on the notation detector's evidence hits per memory — the same
#: "name at most five" bar as the title's evidence list.
NOTATION_MATCH_CAP = 5


def notation_candidates(
    store: Store,
    *,
    scan_cap: int = 2000,
    limit: int = 50,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
) -> list[GardenCandidate]:
    """Propose one anchored precis-notation-canon fix per memory per pass.

    Flags authored-prose spans outside quotes, DOI entries, code and math that break
    the memory notation canon (gr662596), via
    :func:`precis.taproot.notation.lint_authored_notation_spans`; DREAMs and
    memories with no token-anchored hit are skipped. The candidate carries
    the first hit's anchored op (``text=None``: the evaluator supplies the
    canon-correct replacement) and up to :data:`NOTATION_MATCH_CAP` evidence
    hits with spans. One fix per pass: the key is suffixed with the hit's
    code and token hash, so applying it re-opens the next violation as a new
    question on the changed body. ``formula-ascii-subscript`` is never
    flagged (the detector excludes it; see the notation module). Dispatcher
    deadline; proposal-only, like the other memory-review detectors.
    """
    from precis.content import stood_down

    if message := stood_down("memory", "notation candidates"):
        import logging

        logging.getLogger(__name__).info(message)
        return []

    if limit <= 0 or scan_cap <= 0:
        return []
    from precis.taproot.notation import lint_authored_notation_spans

    key = "notation:memory"
    window, nxt = _scan_window(
        store, "memory", after=(cursors or {}).get(key, 0), size=scan_cap
    )
    out: list[GardenCandidate] = []
    for rid, body, sha in _memory_bodies(store, window):
        hits = [h for h in lint_authored_notation_spans(body) if h[1] is not None]
        if not hits:
            continue
        code, token, start, end = hits[0]
        out.append(
            GardenCandidate(
                detector="notation",
                action="rewrite",
                target_kind="ref",
                target_id=rid,
                title=f"me{rid} breaks precis-notation-canon ({code}: {token})",
                evidence={
                    "hits": [
                        {"code": c, "token": t, "span": [s, e]}
                        for c, t, s, e in hits[:NOTATION_MATCH_CAP]
                    ],
                    "content_sha": sha,
                },
                payload={
                    "base_sha": sha,
                    "ops": [
                        {"find": body[start:end], "text": None, "span": [start, end]}
                    ],
                    "match_cap": NOTATION_MATCH_CAP,
                    "matches_capped": len(hits) > NOTATION_MATCH_CAP,
                },
            )
        )
        if len(out) >= limit:
            nxt = rid
            break
    if next_cursors is not None:
        next_cursors[key] = nxt
    return out


RESTATED_SENTENCE_CAP = 128
RESTATED_NODE_SENTENCE_CAP = 20
RESTATED_MATCH_CAP = 20
RESTATED_MIN_COSINE = 0.9
RESTATED_MIN_LEXICAL = 0.7
RESTATED_EMBED_SECONDS = 10.0
_RESTATED_PREFIX = "restated_claim:"
_SENTENCE = re.compile(r"\S[\s\S]*?(?:[.!?](?=\s|$)|$)")
_BOILERPLATE = re.compile(r"^(?:source|left|meta|title)\s*:", re.IGNORECASE)
_OWNER_RANK = {"section:reference": 0, "section:gotchas": 1, "section:threads": 2}


def _claim_sentences(
    body: str, title: str, *, min_words: int = 8, include_metadata: bool = False
) -> Iterator[tuple[str, list[int]]]:
    """Exact sentence spans, omitting short text, headings and metadata lines.

    Join soft-wrapped prose within a paragraph; a boilerplate line terminates
    the paragraph so it cannot leak into a neighbouring sentence's span.
    """
    start = 0
    paragraph_start: int | None = None
    ranges: list[tuple[int, int]] = []
    for line in body.splitlines(keepends=True):
        clean = line.strip()
        plain = re.sub(r"^[*_-]+\s*", "", clean).strip("*_ ")
        excluded = not clean or (
            not include_metadata
            and (
                clean.startswith("#")
                or plain == title.strip()
                or bool(_BOILERPLATE.match(plain))
            )
        )
        if excluded and paragraph_start is not None:
            ranges.append((paragraph_start, start))
            paragraph_start = None
        elif not excluded and paragraph_start is None:
            paragraph_start = start
        start += len(line)
    if paragraph_start is not None:
        ranges.append((paragraph_start, len(body)))
    for begin, end in ranges:
        for match in _SENTENCE.finditer(body, begin, end):
            text = match.group().rstrip()
            if len(re.findall(r"\b\w+\b", text)) >= min_words:
                yield text, [match.start(), match.start() + len(text)]


def _restated_window(
    store: Store, saved: dict[str, int], size: int
) -> tuple[int, list[int]]:
    """One live section:index hub's descendants, excluding nested hubs.

    UNION deduplicates recursive paths, including cycles. Only live memory
    parents are traversed; a retired summary cannot establish shared scope.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT r.ref_id FROM refs r JOIN ref_tags rt USING (ref_id) "
            "JOIN tags t USING (tag_id) WHERE r.kind = 'memory' "
            "AND r.retired_at IS NULL AND t.namespace = 'OPEN' AND t.value = %s "
            "AND r.ref_id > %s ORDER BY r.ref_id LIMIT 1",
            (INDEX_TAG, saved.get(_RESTATED_PREFIX + "after_hub", 0)),
        ).fetchone()
        if row is None:
            return 0, []
        hub = int(row[0])
        after = (
            saved.get(_RESTATED_PREFIX + "memory", 0)
            if saved.get(_RESTATED_PREFIX + "hub") == hub
            else 0
        )
        rows = conn.execute(
            "WITH RECURSIVE members(ref_id) AS (SELECT %s::bigint UNION "
            "SELECT r.ref_id FROM members m JOIN links l ON l.dst_ref_id = m.ref_id "
            "JOIN refs r ON r.ref_id = l.src_ref_id WHERE l.relation = 'part-of' "
            "AND r.kind = 'memory' AND r.retired_at IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
            "WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN' AND t.value = %s)) "
            "SELECT ref_id FROM members WHERE ref_id <> %s AND ref_id > %s "
            "ORDER BY ref_id LIMIT %s",
            (hub, INDEX_TAG, hub, after, size),
        ).fetchall()
    return hub, [int(row[0]) for row in rows]


def _restated_embeddings(store: Store, texts: list[str]) -> list[list[float]]:
    """Use the configured embedder only if it matches the registry default.

    No cold local model load, mock fallback, LLM route or stored-vector fill.
    The caller bounds construction, readiness, identity and the batch together.
    """
    from precis.config import load_config
    from precis.embedder import make_embedder_from_config

    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT name, dim FROM embedders WHERE is_default = TRUE "
            "ORDER BY name LIMIT 1"
        ).fetchone()
    if row is None:
        raise RuntimeError("default embedder unavailable")
    embedder = make_embedder_from_config(load_config(), dim=int(row[1]))
    if (
        not getattr(embedder, "is_production", True)
        or not embedder.is_ready()
        or embedder.model != str(row[0])
        or embedder.dim != int(row[1])
    ):
        raise RuntimeError("configured embedder is not the ready default embedder")
    vectors = embedder.embed(texts)
    array = np.asarray(vectors, dtype=float)
    if (
        array.shape != (len(texts), int(row[1]))
        or not np.isfinite(array).all()
        or (np.linalg.norm(array, axis=1) == 0).any()
    ):
        raise ValueError("default embedder returned invalid vectors")
    return vectors


def restated_claim_candidates(
    store: Store,
    *,
    scan_cap: int = 2000,
    limit: int = 50,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
    not_checked: dict[str, str] | None = None,
) -> list[GardenCandidate]:
    """Propose one keeper and sentence-to-handle rewrites within a hub window.

    At most 128 sentences (20 per node) are embedded per tick. Candidate
    pairs resume inside the same window when limit fills; completed windows
    advance by memory id, completed hubs by hub id. Comparisons stay within
    each window, not an exhaustive comparison of the corpus.
    The dispatcher bounds SQL too; the embed batch has its own shorter bound.
    """
    from precis.content import stood_down

    if message := stood_down("memory", "restated claim candidates"):
        import logging

        logging.getLogger(__name__).info(message)
        return []

    if limit <= 0 or scan_cap <= 0:
        return []
    saved = dict(cursors or {})
    size = min(scan_cap, RESTATED_SENTENCE_CAP)
    hub, window = _restated_window(store, saved, size)
    if not hub:
        if next_cursors is not None:
            next_cursors.update(
                {
                    _RESTATED_PREFIX + key: 0
                    for key in ("hub", "after_hub", "memory", "pair")
                }
            )
        return []
    refs = store.fetch_refs_by_ids(window)
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT rt.ref_id, t.value FROM ref_tags rt JOIN tags t USING (tag_id) "
            "WHERE rt.ref_id = ANY(%s) AND t.namespace = 'OPEN' "
            "AND t.value = ANY(%s)",
            (window, list(_OWNER_RANK)),
        ).fetchall()
    ranks: dict[int, int] = {}
    for rid, tag in rows:
        ranks[int(rid)] = min(ranks.get(int(rid), 3), _OWNER_RANK[str(tag)])
    sentences: list[tuple[int, str, list[int]]] = []
    shas: dict[str, str] = {}
    capped: set[int] = set()
    bodies = {rid: (body, sha) for rid, body, sha in _memory_bodies(store, window)}
    last = 0
    window_capped = False
    for rid in window:
        if rid not in bodies:
            last = rid
            continue
        body, sha = bodies[rid]
        spans = list(
            islice(
                _claim_sentences(body, refs[rid].title or ""),
                RESTATED_NODE_SENTENCE_CAP + 1,
            )
        )
        if (
            len(sentences) + min(len(spans), RESTATED_NODE_SENTENCE_CAP)
            > RESTATED_SENTENCE_CAP
        ):
            window_capped = True
            break
        if len(spans) > RESTATED_NODE_SENTENCE_CAP:
            capped.add(rid)
        sentences.extend(
            (rid, text, span) for text, span in spans[:RESTATED_NODE_SENTENCE_CAP]
        )
        shas[str(rid)] = sha
        last = rid

    grouped: dict[tuple[int, int], list[dict[str, Any]]] = {}
    matches_capped: set[tuple[int, int]] = set()
    if len({rid for rid, _, _ in sentences}) >= 2:
        budget = RESTATED_EMBED_SECONDS
        if (deadline := deadline_at()) is not None:
            budget = min(budget, max(0.001, deadline - time.monotonic() - 0.1))
        try:
            vectors = call_with_deadline(
                lambda: _restated_embeddings(store, [text for _, text, _ in sentences]),
                deadline_s=budget,
                label="garden:restated_claim:embed",
            )
        except (RuntimeError, ValueError, OSError, ImportError) as exc:
            # DeadlineExceeded inherits TimeoutError/OSError. Never turn an
            # unavailable semantic source into a lexical-only finding.
            if not_checked is not None:
                not_checked["restated_claim"] = "embedder_unavailable"
            log.info("garden: restated_claim not_checked (%s)", type(exc).__name__)
            return []
        for i, (a, a_text, a_span) in enumerate(sentences):
            for j in range(i + 1, len(sentences)):
                b, b_text, b_span = sentences[j]
                if a == b:
                    continue
                cosine = 1.0 - _cosine(vectors[i], vectors[j])
                overlap = lexical_overlap(a_text, b_text)
                if cosine < RESTATED_MIN_COSINE and overlap < RESTATED_MIN_LEXICAL:
                    continue
                keeper, target = sorted(
                    (a, b), key=lambda rid: (ranks.get(rid, 3), rid)
                )
                key = (target, keeper)
                matches = grouped.setdefault(key, [])
                if len(matches) == RESTATED_MATCH_CAP:
                    matches_capped.add(key)
                    continue
                matches.append(
                    {
                        "target": {
                            "text": a_text if target == a else b_text,
                            "span": a_span if target == a else b_span,
                        },
                        "keeper": {
                            "text": a_text if keeper == a else b_text,
                            "span": a_span if keeper == a else b_span,
                        },
                        "distance": 1.0 - cosine,
                        "lexical_overlap": overlap,
                    }
                )
    pairs = sorted(grouped)
    offset = (
        saved.get(_RESTATED_PREFIX + "pair", 0)
        if saved.get(_RESTATED_PREFIX + "hub") == hub
        else 0
    )
    out: list[GardenCandidate] = []
    for target, keeper in pairs[offset : offset + limit]:
        matches = grouped[(target, keeper)]
        ops: list[dict[str, Any]] = []
        seen: set[tuple[int, ...]] = set()
        for match in matches:
            span = match["target"]["span"]
            if tuple(span) not in seen:
                seen.add(tuple(span))
                ops.append(
                    {
                        "find": match["target"]["text"],
                        "span": span,
                        "text": f"See me{keeper}.",
                    }
                )
        out.append(
            GardenCandidate(
                detector="restated_claim",
                action="rewrite",
                target_kind="ref",
                target_id=target,
                other_id=keeper,
                title=f"me{target} restates a claim in me{keeper}",
                evidence={
                    "hub": f"me{hub}",
                    "matches": matches,
                    "content_sha": shas[str(target)],
                    "keeper_sha": shas[str(keeper)],
                    "owner_ranks": {
                        str(rid): ranks.get(rid, 3) for rid in (target, keeper)
                    },
                },
                payload={
                    "base_sha": shas[str(target)],
                    "shas": {str(rid): shas[str(rid)] for rid in (target, keeper)},
                    "keeper": f"me{keeper}",
                    "ops": ops,
                    "matches_capped": (target, keeper) in matches_capped,
                    "match_cap": RESTATED_MATCH_CAP,
                    "sentences_capped": bool(capped & {target, keeper})
                    or window_capped,
                    "sentence_cap": RESTATED_SENTENCE_CAP,
                },
            )
        )
    if next_cursors is not None:
        more_pairs = offset + len(out) < len(pairs)
        more_nodes = window_capped or len(window) == size
        next_cursors.update(
            {
                _RESTATED_PREFIX + "hub": hub if more_pairs or more_nodes else 0,
                _RESTATED_PREFIX + "after_hub": saved.get(
                    _RESTATED_PREFIX + "after_hub", 0
                )
                if more_pairs or more_nodes
                else hub,
                _RESTATED_PREFIX + "memory": saved.get(_RESTATED_PREFIX + "memory", 0)
                if more_pairs
                else (last if more_nodes else 0),
                _RESTATED_PREFIX + "pair": offset + len(out) if more_pairs else 0,
            }
        )
    return out


#: Compaction triggers (gr561025): no node retires and no sentence drops
#: before a per-sentence plan runs. ``expired`` reads the same expiry the
#: review_due detector computes (meta.expires, else the shape default);
#: ``cold`` is zero reads in COMPACT_COLD_DAYS on an older node
#: (``ref_reads``, 0261). Cold alone qualifies decaying shapes (thread,
#: snapshot, incident, campaign); standing memories retain cold evidence
#: when history qualifies (gr732284). ``history`` is at least half the
#: non-empty lines carrying a date, a sha or a landed/shipped/done
#: marker; and ``retire_proposal`` is any undecided garden retire
#: proposal on the node — compaction runs before that retirement may
#: apply.
COMPACT_COLD_DAYS = 90
COMPACT_HISTORY_MIN = 0.5
COMPACT_SENTENCE_CAP = 128
COMPACT_RELATED_CAP = 24
COMPACT_SCAN_CAP = 256
COMPACT_CANDIDATE_CAP = 8
#: Raw proposal rows the keeper-history page reads per keeper per pass,
#: independent of how many partners qualify (review td800465, second
#: half): the partner LIMIT alone still walked a keeper's whole index
#: span whenever fewer than COMPACT_RELATED_CAP partners qualified —
#: decided history accumulates unboundedly on a long-lived keeper, which
#: is exactly the 100%-skip failure gr800411 measured. The page reads
#: the (keeper, target_id, review_id) index in its own order continuing
#: past the run's saved cursor, so the LIMIT binds the scan itself and
#: the window moves: a keeper whose history outruns the bound reports
#: the partners inside this pass's page (fewer than the cap is normal),
#: and the rest surface as later passes reach them — a fixed prefix
#: would hide them behind an unchanged first page forever.
COMPACT_KEEPER_HISTORY_CAP = 256
#: Chunk rows each firing ref's recall ANN probe fetches before the
#: distance floor and top-``PRUNE_TOP_K`` pick (gr800411, review
#: td800465): a ref can hold several ``card_combined`` chunks, so the
#: probe reads a few times ``PRUNE_TOP_K`` rows to leave ``PRUNE_TOP_K``
#: distinct neighbours after per-ref dedup — a bounded approximate scan,
#: never a census.
_COMPACT_RECALL_PROBE = 32
_SHA_TOKEN = re.compile(r"\b[0-9a-f]{7,40}\b")
_HISTORY_WORD = re.compile(r"\b(?:landed|shipped|done)\b", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class _CompactRow:
    ref_id: int
    title: str
    body: str
    meta: dict[str, Any]
    sections: frozenset[str]
    open_tags: frozenset[str]
    updated_at: datetime
    created_at: datetime
    n_agent: int
    n_human: int
    last_read_at: datetime | None


def _compact_rows(store: Store, ids: list[int]) -> list[_CompactRow]:
    """Body, expiry inputs and the read counter in one snapshot, no DREAMs.

    No ``precis_target_sha`` here: it hashes the whole node and, run over
    the full scan window, outran the detector deadline (gr784635); the
    caller pins it for the rows that fire only."""
    if not ids:
        return []
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT r.ref_id, r.title, coalesce((SELECT string_agg(c.text, E'\\n' "
            "ORDER BY c.ord, c.chunk_id) FROM chunks c WHERE c.ref_id = r.ref_id "
            "AND c.chunk_kind = 'memory_body' AND c.ord >= 0 "
            "AND c.retired_at IS NULL), ''), "
            "r.meta, ARRAY(SELECT substring(t.value FROM 9) "
            "FROM ref_tags rt JOIN tags t USING (tag_id) "
            "WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN' "
            "AND starts_with(t.value, 'section:')), "
            "ARRAY(SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id) "
            "WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'), "
            "r.updated_at, r.created_at, coalesce(rr.n_agent, 0), "
            "coalesce(rr.n_human, 0), "
            "greatest(rr.last_agent_at, rr.last_human_at) "
            "FROM refs r LEFT JOIN ref_reads rr ON rr.ref_id = r.ref_id "
            "WHERE r.ref_id = ANY(%s) AND r.kind = 'memory' "
            "AND r.retired_at IS NULL AND NOT EXISTS ("
            "SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
            "WHERE rt.ref_id = r.ref_id AND t.namespace = 'DREAM') ORDER BY r.ref_id",
            (ids,),
        ).fetchall()
    return [
        _CompactRow(
            int(rid),
            title,
            body,
            meta or {},
            frozenset(sections),
            frozenset(open_tags),
            updated,
            created,
            int(na),
            int(nh),
            last,
        )
        for rid, title, body, meta, sections, open_tags, updated, created, na, nh, last in rows
    ]


#: The retirement proposal decision check (gr800411): a decision
#: appends a ``garden.resolves`` row naming the proposal's review_id; the
#: proposal's own 'proposed' verdict is never rewritten. The probe is an
#: index-only dive on reviews_garden_resolves_idx (migration
#: 0375_reviews_garden_keeper_idx) keyed
#: on the extracted id — the earlier shapes re-scanned ``reviews`` once
#: per pending row (gr732283), then once per pending row's *target*;
#: both grew with history the deadline cannot afford. The LIKE pattern
#: stays a literal (psycopg ``%%``): a bound parameter cannot be proven
#: to match the partial index's ``note LIKE`` predicate under a generic
#: prepared plan, so the planner could fall back to scanning the ledger.
_UNDECIDED_PROPOSAL_SQL = (
    "AND NOT EXISTS (SELECT 1 FROM reviews d WHERE d.note LIKE "
    "'%%\"resolves\"%%' AND substring(d.note from "
    "'\"resolves\": (\\d+)') = p.review_id::text OFFSET 0)"
)


# The expression matches the partial index and keeps the planner from
# walking the global review_id index through unrelated proposals.
_RETIRE_HISTORY_SQL = (
    "SELECT p.review_id, p.review_id + 0 AS page_id FROM reviews p WHERE p.target_kind = 'ref' "
    "AND p.target_id = k.tid AND p.verdict = 'proposed' "
    "AND p.note LIKE '%%\"garden\"%%' "
    'AND p.note LIKE \'%%"action": "retire"%%\' '
)


def _pending_retire_proposals(
    store: Store,
    ids: list[int],
    *,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
) -> dict[int, list[int]]:
    """Page raw retire history on ticks; check all history at the apply gate."""
    if not ids:
        return {}
    saved = cursors or {}
    keys = {rid: f"compact:retire:{rid}" for rid in ids}
    cap = COMPACT_KEEPER_HISTORY_CAP
    with store.pool.connection() as conn:
        if next_cursors is None:
            rows = conn.execute(
                "SELECT k.tid, ARRAY(SELECT p.review_id FROM ("
                + _RETIRE_HISTORY_SQL
                + ") p WHERE true "
                + _UNDECIDED_PROPOSAL_SQL
                + " ORDER BY p.page_id DESC LIMIT %s), 0, NULL "
                "FROM unnest(%s::bigint[]) AS k(tid)",
                (cap, ids),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT k.tid, s.pending, s.raw_count, s.last_id "
                "FROM unnest(%s::bigint[], %s::bigint[]) AS k(tid, before) "
                "CROSS JOIN LATERAL ("
                "SELECT array_agg(p.review_id ORDER BY p.review_id DESC) "
                "FILTER (WHERE true "
                + _UNDECIDED_PROPOSAL_SQL
                + ") AS pending, count(*) AS raw_count, min(p.review_id) AS last_id "
                "FROM ("
                + _RETIRE_HISTORY_SQL
                + "AND p.review_id + 0 < k.before ORDER BY page_id DESC LIMIT %s"
                ") p) s",
                (ids, [saved.get(keys[rid], 0) or 2**63 - 1 for rid in ids], cap),
            ).fetchall()
    out: dict[int, list[int]] = {}
    for target_id, pending, raw_count, last_id in rows:
        key = keys[target_id]
        if pending:
            out[target_id] = sorted(pending)
            # Keep a discovered trigger visible until the proposals resolve.
            continue
        if next_cursors is not None:
            if raw_count == cap:
                next_cursors[key] = last_id
            elif key in saved:
                next_cursors[key] = 0
    return out


def _compact_related(
    store: Store,
    ids: list[int],
    *,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
) -> dict[int, dict[str, list[int]]]:
    """The live-memory neighbourhood a compaction may move claims into.

    Hub parents and their live children, qualifies targets, the remaining
    outgoing-edge neighbours, ``+recall`` card neighbours inside the
    recall floor, and pending ``restated_claim`` matches — every
    destination the compaction brief names. Bounded per node; the apply
    door refuses plan edits to refs outside this set, and only live
    memory refs ever enter it (``_checked_compact_plan`` requires the
    whole set live). Both restated legs page their firing ref's index
    span in index order — ``cursors``/``next_cursors`` carry the
    ``compact:restated:<ref>:t``/``:r`` keeper position and the
    ``compact:restated:<ref>:tr`` target position like the ref-window
    detectors' ``<detector>:<kind>`` keys — so each bounded page is a
    moving window (gr800411). Both legs get evidence slots when both
    have matches. Each cursor stops before its first unsurfaced match
    and wraps only after its history is exhausted. The
    recall leg is the same bounded approximate ANN probe shape as
    :func:`_grab_bag_homes`: a probe can miss a valid neighbour, so a
    short ``recall`` bucket is "none found", never a census.
    """
    related: dict[int, dict[str, list[int]]] = {
        rid: {
            "parents": [],
            "siblings": [],
            "qualifies": [],
            "neighbours": [],
            "recall": [],
            "restated": [],
        }
        for rid in ids
    }
    if not ids:
        return related
    with store.pool.connection() as conn:
        parent_rows = conn.execute(
            "SELECT l.src_ref_id, l.dst_ref_id FROM links l JOIN refs r "
            "ON r.ref_id = l.dst_ref_id WHERE l.relation = 'part-of' "
            "AND l.src_ref_id = ANY(%s) AND r.kind = 'memory' "
            "AND r.retired_at IS NULL",
            (ids,),
        ).fetchall()
        by_parent: dict[int, list[int]] = {}
        for src, dst in parent_rows:
            related[int(src)]["parents"].append(int(dst))
            by_parent.setdefault(int(dst), []).append(int(src))
        if by_parent:
            sib_rows = conn.execute(
                "SELECT l.dst_ref_id, l.src_ref_id FROM links l JOIN refs r "
                "ON r.ref_id = l.src_ref_id WHERE l.relation = 'part-of' "
                "AND l.dst_ref_id = ANY(%s) AND r.kind = 'memory' "
                "AND r.retired_at IS NULL",
                (list(by_parent),),
            ).fetchall()
            for parent, child in sib_rows:
                for rid in by_parent[int(parent)]:
                    if int(child) != rid:
                        related[rid]["siblings"].append(int(child))
        edge_rows = conn.execute(
            "SELECT l.src_ref_id, l.dst_ref_id, l.relation FROM links l "
            "JOIN refs r ON r.ref_id = l.dst_ref_id "
            "WHERE l.src_ref_id = ANY(%s) AND l.relation <> 'part-of' "
            "AND r.kind = 'memory' AND r.retired_at IS NULL",
            (ids,),
        ).fetchall()
        # Undecided restated_claim proposals pair a restating memory with
        # the keeper holding its claim — either side is a named match,
        # and both sides page per firing ref under the same raw-row bound
        # with a per-row resolves-index dive for decided-ness (gr800411,
        # review td800465) — a decision appends a garden.resolves row; it
        # never rewrites the proposal's 'proposed' verdict, so decided
        # history accumulates on either side of the match. The keeper
        # lives in the note payload, so that side probes
        # reviews_garden_keeper_idx by the firing refs' handles — a scan
        # keyed on actor alone re-read every proposal the garden ever
        # minted. The keeper substring must stay a literal: the index
        # expression cannot match a bound parameter. The actor, kind,
        # verdict and detector predicates are literals for the same
        # reason — under a generic prepared plan a bound parameter
        # cannot be proven to match the partial index's predicates, so
        # the planner could fall back to scanning the ledger. Only
        # emit_proposal writes a garden ``"detector"`` note, so the
        # actor+detector scope loses no row. The keeper value is the
        # same regex extraction the index keys on — immune to a non-JSON
        # note carrying the literal, where a ``::jsonb`` dig would raise.
        from precis.graph.garden.proposals import GARDEN_ACTOR

        # The keeper side pages the composite reviews_garden_keeper_idx
        # (migration 0375_reviews_garden_keeper_idx) in the index's own
        # (target_id, review_id)
        # order under one raw-row bound per keeper per pass (gr800411,
        # review td800465). The page is the next
        # COMPACT_KEEPER_HISTORY_CAP entries past the cursor saved on the
        # run's meta.garden (``compact:restated:<ref>:t``/``:r``): the
        # bound is on rows read, not partners qualified, so a keeper
        # whose eligible partners number under COMPACT_RELATED_CAP still
        # reads at most HISTORY rows — the partner-LIMIT-only shape it
        # replaced walked the whole span whenever a keeper's decided
        # history sat between the scan and its last qualifying partner,
        # which is the 100%-skip failure the alerts measured. The cursor
        # turns the bound from a fixed prefix into a moving window: a
        # plain LIMIT re-read the same first entries every pass and
        # could hide a pending partner behind an unchanged prefix
        # forever. A full page resumes at its last entry, a short page
        # wraps to the keeper's first entry when all matches surfaced.
        # A pass that cuts matches resumes at the last surfaced match.
        # Qualification happens inside the page: a per-row dive on
        # reviews_garden_resolves_idx drops decided proposals (a
        # decision appends a garden.resolves row; the proposal keeps its
        # 'proposed' verdict), the GROUP BY yields each surviving
        # partner once with its last undecided review_id, and one refs
        # probe per distinct partner drops the retired — each probe
        # carries OFFSET 0 so the planner keeps it a correlated subplan
        # instead of a hash semi-join. A partner reports when any of
        # its proposals inside the current page is undecided — one
        # whose only undecided rows sit past the page edge reports on
        # the pass the window reaches them: explicit truncation, never
        # a census. The partner-level EXISTS re-walk this replaced
        # could scan a live partner's entire decided span before dying
        # — decided history now costs only its own page rows. The
        # literal actor/detector predicates match the partial index's
        # predicate so they imply index membership and are never
        # re-evaluated; the keeper substring must stay a literal, the
        # index expression cannot match a bound parameter. The m join
        # keeps every keeper in the result even on an empty page — the
        # cursor must still advance or wrap — so a bare CROSS JOIN
        # cannot serve.
        keeper_matches: dict[int, list[tuple[int, int]]] = {rid: [] for rid in ids}
        keepers = [f"me{i}" for i in ids]
        saved = cursors or {}
        page_stats: dict[int, tuple[int, int, Any, Any]] = {}
        for (
            ord_,
            partner,
            part_r,
            live_count,
            last_t,
            last_r,
            page_rows,
        ) in conn.execute(
            "SELECT k.ord, s.partner, s.part_r, s.live_count, "
            "s.last_t, s.last_r, s.page_rows FROM unnest("
            "%(keepers)s::text[], %(ats)s::bigint[], %(ars)s::bigint[]) "
            "WITH ORDINALITY AS k(keeper, at, ar, ord) "
            "CROSS JOIN LATERAL ("
            "WITH pg AS MATERIALIZED ("
            "SELECT p.target_id, p.review_id FROM reviews p "
            f"WHERE p.actor = '{GARDEN_ACTOR}' AND p.target_kind = 'ref' "
            "AND p.verdict = 'proposed' "
            'AND p.note LIKE \'%%"detector": "restated_claim"%%\' '
            'AND substring(p.note from \'"keeper": "(me[0-9]+)"\') '
            "= k.keeper AND (p.target_id, p.review_id) > (k.at, k.ar) "
            "ORDER BY p.target_id, p.review_id LIMIT %(history)s), "
            "qual AS (SELECT pg.target_id AS partner, max(pg.review_id) "
            "AS part_r FROM pg WHERE NOT EXISTS ("
            "SELECT 1 FROM reviews d WHERE d.note LIKE "
            "'%%\"resolves\"%%' AND substring(d.note from "
            "'\"resolves\": (\\d+)') = pg.review_id::text OFFSET 0) "
            "GROUP BY pg.target_id), live AS ("
            "SELECT partner, part_r FROM qual WHERE EXISTS ("
            "SELECT 1 FROM refs l WHERE l.ref_id = qual.partner "
            "AND l.kind = 'memory' AND l.retired_at IS NULL OFFSET 0)), "
            "q AS (SELECT partner, part_r, count(*) OVER () AS live_count "
            "FROM live ORDER BY partner LIMIT %(cap)s), m AS ("
            "SELECT count(*) AS page_rows, "
            "(SELECT t.target_id FROM pg t ORDER BY t.target_id DESC, "
            "t.review_id DESC LIMIT 1) AS last_t, "
            "(SELECT t.review_id FROM pg t ORDER BY t.target_id DESC, "
            "t.review_id DESC LIMIT 1) AS last_r FROM pg) "
            "SELECT q.partner, q.part_r, q.live_count, m.last_t, "
            "m.last_r, m.page_rows FROM m LEFT JOIN q ON true "
            ") s ORDER BY k.ord, s.partner",
            {
                "keepers": keepers,
                "ats": [int(saved.get(f"compact:restated:{i}:t", 0)) for i in ids],
                "ars": [int(saved.get(f"compact:restated:{i}:r", 0)) for i in ids],
                "history": COMPACT_KEEPER_HISTORY_CAP,
                "cap": COMPACT_RELATED_CAP,
            },
        ).fetchall():
            o = int(ord_)
            page_stats[o] = (
                int(page_rows),
                int(live_count or 0),
                last_t,
                last_r,
            )
            if partner is None:
                continue
            keeper_matches[ids[o - 1]].append((int(partner), int(part_r)))
        # The target side is the same moving page over the firing ref's
        # own proposal history: decided restated proposals accumulate on
        # a busy target exactly the way they do on a busy keeper, so the
        # flat reviews_target_idx scan it replaces carried the same
        # 100%-skip risk (gr800411, review td800465). The page reads the
        # next COMPACT_KEEPER_HISTORY_CAP proposed-verdict restated rows
        # in review_id order past ``compact:restated:<ref>:tr``, decided
        # rows die in a resolves-index dive inside the page, a refs dive
        # drops dead or non-memory keepers (the extracted handle's digits
        # are the ref id — ``substring(keeper from 3)``), and at most
        # COMPACT_RELATED_CAP live undecided rows report. The m join
        # keeps every target in the result even on an empty page, so
        # the cursor can still advance or wrap.
        target_matches: dict[int, list[tuple[int, int]]] = {rid: [] for rid in ids}
        tpage_stats: dict[int, tuple[int, int, Any]] = {}
        for ord_, rev, keeper_raw, live_count, last_r, page_rows in conn.execute(
            "SELECT k.ord, s.review_id, s.keeper, s.live_count, s.last_r, "
            "s.page_rows FROM unnest(%(ids)s::bigint[], %(ats)s::bigint[]) "
            "WITH ORDINALITY AS k(tid, at, ord) JOIN LATERAL ("
            "WITH pg AS MATERIALIZED ("
            "SELECT p.review_id, "
            'substring(p.note from \'"keeper": "(me[0-9]+)"\') AS keeper '
            "FROM reviews p WHERE p.target_kind = 'ref' "
            "AND p.target_id = k.tid AND p.verdict = 'proposed' "
            'AND p.note LIKE \'%%"detector": "restated_claim"%%\' '
            "AND p.review_id > k.at ORDER BY p.review_id "
            "LIMIT %(history)s), "
            "qual AS (SELECT pg.review_id, pg.keeper FROM pg WHERE NOT EXISTS ("
            "SELECT 1 FROM reviews d WHERE d.note LIKE "
            "'%%\"resolves\"%%' AND substring(d.note from "
            "'\"resolves\": (\\d+)') = pg.review_id::text OFFSET 0)), "
            "live AS (SELECT qual.review_id, qual.keeper FROM qual "
            "WHERE EXISTS (SELECT 1 FROM refs l WHERE l.ref_id = "
            "substring(qual.keeper from 3)::bigint AND l.kind = 'memory' "
            "AND l.retired_at IS NULL OFFSET 0)), "
            "q AS (SELECT review_id, keeper, count(*) OVER () AS live_count "
            "FROM live ORDER BY review_id LIMIT %(cap)s), m AS ("
            "SELECT count(*) AS page_rows, "
            "(SELECT r.review_id FROM pg r ORDER BY r.review_id DESC "
            "LIMIT 1) AS last_r FROM pg) "
            "SELECT q.review_id, q.keeper, q.live_count, m.last_r, "
            "m.page_rows FROM m LEFT JOIN q ON true) s ON true "
            "ORDER BY k.ord, s.review_id",
            {
                "ids": ids,
                "ats": [int(saved.get(f"compact:restated:{i}:tr", 0)) for i in ids],
                "history": COMPACT_KEEPER_HISTORY_CAP,
                "cap": COMPACT_RELATED_CAP,
            },
        ).fetchall():
            o = int(ord_)
            tpage_stats[o] = (int(page_rows), int(live_count or 0), last_r)
            if rev is None:
                continue
            target_matches[ids[o - 1]].append((int(keeper_raw[2:]), int(rev)))
    for src, dst, relation in edge_rows:
        bucket = "qualifies" if str(relation) == "qualifies" else "neighbours"
        related[int(src)][bucket].append(int(dst))
    for o, rid in enumerate(ids, 1):
        keeper_page = keeper_matches[rid]
        target_page = target_matches[rid]
        # Reserve half the slots for target matches when they need them.
        # The target leg can use any remaining slots after the keeper leg.
        reserved = min(COMPACT_RELATED_CAP // 2, len({p for p, _ in target_page}))
        visible = {p for p, _ in keeper_page[: COMPACT_RELATED_CAP - reserved]}
        for partner, _ in target_page:
            if len(visible) == COMPACT_RELATED_CAP:
                break
            visible.add(partner)
        related[rid]["restated"] = sorted(visible)
        if next_cursors is None:
            continue
        keeper_rows, keeper_count, last_t, last_r = page_stats[o]
        target_rows, target_count, target_last = tpage_stats[o]
        prefix = f"compact:restated:{rid}:"
        for page, count, raw_count, end, suffixes in (
            (keeper_page, keeper_count, keeper_rows, (last_t, last_r), ("t", "r")),
            (target_page, target_count, target_rows, (target_last,), ("tr",)),
        ):
            consumed = 0
            for partner, _ in page:
                if partner not in visible:
                    break
                consumed += 1
            if consumed < count:
                position = (
                    page[consumed - 1][-len(suffixes) :]
                    if consumed
                    else tuple(saved.get(prefix + suffix, 0) for suffix in suffixes)
                )
            elif raw_count >= COMPACT_KEEPER_HISTORY_CAP:
                position = end
            else:
                position = (0,) * len(suffixes)
            for suffix, value in zip(suffixes, position, strict=True):
                key = prefix + suffix
                if value or key in saved:
                    next_cursors[key] = int(value)
    # HNSW can miss even an identical vector in a clustered corpus
    # (gr817940). Merge an indexed equality lookup with the bounded ANN
    # probe so exact matches do not depend on HNSW graph traversal.
    vecs = _card_vectors(store, ids)
    if vecs:
        from precis.store._chunks_ops import _ann_route, _prepare_filtered_ann

        live_cards = (
            "FROM chunk_embeddings ce "
            "JOIN chunks c ON c.chunk_id = ce.chunk_id "
            "AND c.retired_at IS NULL AND c.chunk_kind = 'card_combined' "
            "JOIN refs r ON r.ref_id = c.ref_id "
            "JOIN embedders em ON em.name = ce.embedder AND em.is_default "
            "WHERE r.kind = 'memory' AND r.retired_at IS NULL "
            "AND r.ref_id <> q.rid AND ce.status = 'ok' AND ce.vector IS NOT NULL "
        )
        with store.pool.connection() as conn:
            # The literal kind predicate lets the planner pick the memory
            # partial HNSW index; it is sound only once the kind fill is
            # proven complete, which is exactly _ann_route's "partial" gate.
            route, _route_kind = _ann_route(conn, "memory", None)
            _prepare_filtered_ann(conn, _COMPACT_RECALL_PROBE)
            recall_rows = conn.execute(
                "SELECT q.rid, n.ref_id, n.d FROM unnest("
                "%(ids)s::bigint[], %(vs)s::text[]) AS q(rid, v) "
                "JOIN LATERAL ("
                "(SELECT DISTINCT r.ref_id, q.v::vector <=> q.v::vector AS d "
                + live_cards
                + "AND (ce.kind = 'memory' OR ce.kind IS NULL) "
                "AND md5(ce.vector::text) = md5(q.v::vector::text) "
                "AND ce.vector = q.v::vector "
                "ORDER BY r.ref_id LIMIT %(top_k)s) "
                "UNION ALL "
                "(SELECT r.ref_id, ce.vector <=> q.v::vector AS d "
                + live_cards
                + ("AND ce.kind = 'memory' " if route == "partial" else "")
                + "ORDER BY ce.vector <=> q.v::vector LIMIT %(probe)s)"
                ") n ON true "
                "ORDER BY q.rid, n.d, n.ref_id",
                {
                    "ids": list(vecs),
                    "vs": [
                        "[" + ",".join(map(str, vec)) + "]" for vec in vecs.values()
                    ],
                    "probe": _COMPACT_RECALL_PROBE,
                    "top_k": PRUNE_TOP_K,
                },
            ).fetchall()
        found_recall: dict[int, set[int]] = {}
        for rid, neighbour, dist in recall_rows:
            d = float(dist)
            # Positive test on purpose: a zero vector gives a NaN distance,
            # and ``d > MAX`` is False for NaN, which would let it through.
            if not d <= PRUNE_MAX_DISTANCE:
                continue
            seen = found_recall.setdefault(int(rid), set())
            if int(neighbour) in seen or len(seen) >= PRUNE_TOP_K:
                continue
            seen.add(int(neighbour))
            related[int(rid)]["recall"].append(int(neighbour))
    for rel in related.values():
        for bucket, values in rel.items():
            rel[bucket] = sorted(set(values))[:COMPACT_RELATED_CAP]
    return related


def _compact_sentences(body: str) -> tuple[list[dict[str, Any]], bool]:
    """Every sentence span in the body, capped — the plan's work list."""
    found = [
        {
            "span": [m.start(), m.start() + len(m.group().rstrip())],
            "text": m.group().rstrip(),
        }
        for m in islice(_SENTENCE.finditer(body), COMPACT_SENTENCE_CAP + 1)
    ]
    return found[:COMPACT_SENTENCE_CAP], len(found) > COMPACT_SENTENCE_CAP


def _compact_expiry(row: _CompactRow) -> tuple[datetime | None, str | None]:
    """The expiry instant and whether meta.expires or the shape supplied it."""
    return effective_expiry(row.title, row.sections, row.meta, row.updated_at)


#: Open tags that make an expired node somebody's standing record, not
#: salvageable scratch: rulings stay until absorbed/archived, specs until
#: built (gr676320).
_EXPIRY_STANDING_TAGS = frozenset({"ruling", "reto-ruling"})

#: Section tags with the same standing force as :data:`_EXPIRY_STANDING_TAGS`.
_EXPIRY_STANDING_SECTIONS = frozenset({"rulings", "specs"})


def _expiry_shields(
    row: _CompactRow, open_dependants: dict[int, list[str]]
) -> list[str]:
    """Why an expired node's ``expired`` trigger must not fire (gr676320).

    Rulings, specs and ``reto-ruling`` nodes are standing records whose
    retirement is a human decision, and a node an open todo/gripe/quest
    still leans on is mid-work — compacting it would break the live link.
    The returned strings name the shield so the evidence can note it.
    """
    shields = [f"tag:{tag}" for tag in sorted(row.open_tags & _EXPIRY_STANDING_TAGS)]
    if any(t.startswith("spec:") for t in row.open_tags):
        shields.append("tag:spec:*")
    shields.extend(
        f"section:{section}"
        for section in sorted(row.sections & _EXPIRY_STANDING_SECTIONS)
    )
    shields.extend(open_dependants.get(row.ref_id, []))
    return shields


def _open_work_dependants(store: Store, ids: list[int]) -> dict[int, list[str]]:
    """Live, non-terminal todo/gripe/quest handles linked to each memory.

    Either link direction counts — a task the node points at and a task
    pointing at the node both mean the node is mid-work. Terminal STATUS
    values are the cross-kind union in
    :data:`precis.todo.BLOCKER_TERMINAL_STATUSES` (todo done/won't-do/
    auto-timeout, gripe wontfix, quest abandoned). The held-proposal
    digest todo links every memory it lists but is bookkeeping about the
    proposal, not work on the node, so it never shields (minting it must
    not stale the very proposal it lists).
    """
    if not ids:
        return {}
    from precis.graph.garden.digest import DIGEST_TAG

    terminals = sorted(BLOCKER_TERMINAL_STATUSES)
    sql = (
        "SELECT m.ref_id, w.ref_id, w.kind FROM links l "
        "JOIN refs m ON m.ref_id = l.{m_col} AND m.kind = 'memory' "
        "JOIN refs w ON w.ref_id = l.{w_col} "
        "WHERE l.{m_col} = ANY(%s) AND w.kind IN ('todo', 'gripe', 'quest') "
        "AND w.retired_at IS NULL AND NOT EXISTS ("
        "SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
        "WHERE rt.ref_id = w.ref_id AND t.namespace = 'STATUS' "
        "AND t.value = ANY(%s)) AND NOT EXISTS ("
        "SELECT 1 FROM ref_tags dt JOIN tags d USING (tag_id) "
        "WHERE dt.ref_id = w.ref_id AND d.namespace = 'OPEN' "
        "AND d.value = %s)"
    )
    out: dict[int, list[str]] = {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            sql.format(m_col="dst_ref_id", w_col="src_ref_id")
            + " UNION "
            + sql.format(m_col="src_ref_id", w_col="dst_ref_id"),
            (ids, terminals, DIGEST_TAG, ids, terminals, DIGEST_TAG),
        ).fetchall()
    for mem_id, work_id, kind in rows:
        handle = try_format(kind, int(work_id)) or f"{kind}:{int(work_id)}"
        out.setdefault(int(mem_id), []).append(f"open {handle}")
    for handles in out.values():
        handles.sort()
    return out


def compact_candidates(
    store: Store,
    *,
    scan_cap: int = 2000,
    limit: int = 50,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
    now: datetime | None = None,
) -> list[GardenCandidate]:
    """Memories owing a per-sentence compaction plan before any retirement.

    Read-only. The evaluator (proposer) fills ``payload.plan``; the apply
    door is ``apply_compact`` behind the memory apply gate. Evidence pins
    only what recomputes identically: mutable figures (read counters) ride
    along only for the trigger that fired on them.

    The ``expired`` trigger is shielded, not deleted (gr676320): a ruling,
    spec or ``reto-ruling`` node is a standing record, and a node an open
    todo/gripe/quest leans on is mid-work. A shielded node gets no
    ``expired`` reason; when another trigger still fires, the evidence
    notes what shielded it. ``review_due`` has no such shield — an expired
    shielded node still owes its review.

    Read a bounded window, then build neighbourhoods and pin their content
    only for the first firing rows. Resume after the last firing row if
    the candidate cap filled before the end of the window.

    Bounds (gr732283): the triggers are evaluated before any per-ref
    neighbourhood work. ``_compact_related`` costs an ANN card probe per
    ref plus a pending-proposal scan — run over the whole ``scan_cap``
    window it outruns ``DETECTOR_DEADLINE_S`` and the detector is
    skipped, so it is built only for the rows a trigger fires on (at
    most ``limit``). ``_open_work_dependants`` checks only expired rows.
    Retirement evidence pages raw indexed history before checking decisions.
    The apply gate uses an exhaustive lookup for older pending proposals.
    Restatement evidence pages the keeper and target indexes, each at
    most ``COMPACT_KEEPER_HISTORY_CAP`` raw rows per pass. Both legs
    share ``COMPACT_RELATED_CAP`` slots and retain unsurfaced matches
    for the next pass. Recall uses a bounded approximate ANN probe per
    firing ref.
    """
    from precis.content import stood_down

    if message := stood_down("memory", "compact candidates"):
        import logging

        logging.getLogger(__name__).info(message)
        return []

    if limit <= 0 or scan_cap <= 0:
        return []
    limit = min(limit, COMPACT_CANDIDATE_CAP)
    key = "compact:memory"
    window, nxt = _scan_window(
        store,
        "memory",
        after=(cursors or {}).get(key, 0),
        size=min(scan_cap, COMPACT_SCAN_CAP),
    )
    rows = _compact_rows(store, window)
    retire_positions: dict[str, int] = {}
    pending_retire = _pending_retire_proposals(
        store,
        [row.ref_id for row in rows],
        cursors=cursors,
        next_cursors=retire_positions if next_cursors is not None else None,
    )
    checked_at = now or datetime.now(UTC)
    expired: dict[int, tuple[datetime, str | None]] = {}
    for row in rows:
        expires, expiry_source = _compact_expiry(row)
        if expires is not None and expires <= checked_at:
            expired[row.ref_id] = (expires, expiry_source)
    dependants = _open_work_dependants(store, sorted(expired))
    firing: list[tuple[_CompactRow, list[str], dict[str, Any]]] = []
    for row in rows:
        retire_key = f"compact:retire:{row.ref_id}"
        if next_cursors is not None and retire_key in retire_positions:
            next_cursors[retire_key] = retire_positions[retire_key]
        reasons: list[str] = []
        evidence: dict[str, Any] = {}
        if (hit := expired.get(row.ref_id)) is not None:
            shields = _expiry_shields(row, dependants)
            if shields:
                evidence["expiry_shielded_by"] = shields
            else:
                reasons.append("expired")
                evidence["expires"] = hit[0].isoformat()
                evidence["expiry_source"] = hit[1]
        nonempty = [line for line in row.body.splitlines() if line.strip()]
        history = sum(
            bool(
                _DATE.search(line)
                or _SHA_TOKEN.search(line)
                or _HISTORY_WORD.search(line)
            )
            for line in nonempty
        )
        history_density = history / len(nonempty) if nonempty else 0.0
        has_history = history_density >= COMPACT_HISTORY_MIN
        decays = memory_expiry_shape(row.title, row.sections)[0] != "standing"
        if (
            (decays or has_history)
            and row.created_at <= checked_at - timedelta(days=COMPACT_COLD_DAYS)
            and (
                row.last_read_at is None
                or row.last_read_at <= checked_at - timedelta(days=COMPACT_COLD_DAYS)
            )
        ):
            reasons.append("cold")
            evidence["created_at"] = row.created_at.isoformat()
            evidence["reads"] = {
                "n_agent": row.n_agent,
                "n_human": row.n_human,
                "last_read_at": row.last_read_at.isoformat()
                if row.last_read_at
                else None,
            }
        if has_history:
            reasons.append("history")
            evidence["history_density"] = round(history_density, 3)
            evidence["history_lines"] = history
            evidence["nonempty_lines"] = len(nonempty)
        if row.ref_id in pending_retire:
            reasons.append("retire_proposal")
            evidence["retire_proposals"] = pending_retire[row.ref_id]
        if not reasons:
            continue
        evidence["reasons"] = reasons
        firing.append((row, reasons, evidence))
        if len(firing) >= limit:
            nxt = row.ref_id
            break
    related = _compact_related(
        store,
        [row.ref_id for row, _, _ in firing],
        cursors=cursors,
        next_cursors=next_cursors,
    )
    shas = _ref_shas(
        store,
        sorted(
            {rid for rel in related.values() for ids in rel.values() for rid in ids}
            | {row.ref_id for row, _, _ in firing}
        ),
    )
    out: list[GardenCandidate] = []
    for row, reasons, evidence in firing:
        if row.ref_id not in shas:
            continue
        evidence = {"content_sha": shas[row.ref_id], **evidence}
        sentences, capped = _compact_sentences(row.body)
        evidence["sentences"] = sentences
        evidence["sentences_capped"] = capped
        evidence["section_tags"] = [
            f"section:{section}" for section in sorted(row.sections)
        ]
        evidence["related"] = related[row.ref_id]
        out.append(
            GardenCandidate(
                detector="compact",
                action="compact",
                target_kind="ref",
                target_id=row.ref_id,
                title=f"me{row.ref_id} owes a compaction plan ({', '.join(reasons)})",
                evidence=evidence,
                payload={
                    "base_sha": shas[row.ref_id],
                    "shas": {
                        str(rid): sha
                        for rid, sha in sorted(shas.items())
                        if rid
                        in {i for ids in related[row.ref_id].values() for i in ids}
                    },
                    "plan": None,
                },
            )
        )
    if next_cursors is not None:
        next_cursors[key] = nxt
    return out


#: ``grab_bag`` (gr561019) — a memory carrying many independent claims is a
#: split candidate: recall cuts on title/hook words, so most of a grab-bag's
#: content is unfindable under its one card. The body leg needs >=4 top-level
#: bullets or headings whose sentence embeddings cluster into >=3 groups; the
#: title leg fires on conjunction/dual/slash/dated-campaign titles on its own.
GRAB_BAG_MIN_ITEMS = 4
GRAB_BAG_MIN_CLUSTERS = 3
GRAB_BAG_SENTENCE_CAP = 32
GRAB_BAG_MIN_WORDS = 4
GRAB_BAG_MAX_DISTANCE = 0.5
GRAB_BAG_EMBED_SECONDS = 10.0
#: Leave time for the last body's bounded ANN home probes and supporting
#: pins.
GRAB_BAG_HOME_RESERVE_SECONDS = 5.0
#: Bounded bodies scanned per tick — each eligible body costs one embed call.
GRAB_BAG_SCAN_CAP = 64
#: A span's home (gr674663) is the nearest other live memory at least this
#: similar — the cluster leg's same-topic bar, restated as a similarity.
GRAB_BAG_HOME_MIN_SIMILARITY = 1.0 - GRAB_BAG_MAX_DISTANCE
#: A home is stricter than a cluster: a 0.6-0.7 neighbour is mostly topical
#: noise (gr827695), so a span names a home only at this similarity.
GRAB_BAG_HOME_FLOOR = 0.75
_GRAB_BAG_HANDLE = re.compile(r"\bme(\d+)\b")
#: Rows each span's ANN probe fetches before the ref-id tie-break picks one:
#: a LIMIT-1 probe already answers "the nearest", the extra rows exist only
#: so an exact-distance tie across refs can still resolve on the lower
#: ref_id. A tie reaching past the probe resolves by index order — any
#: survivor is a valid nearest-owner hint.
_GRAB_BAG_HOME_PROBE = 4
_GRAB_BAG_ITEM = re.compile(r"(?:[-*+]|\d+[.)])\s+\S|#{1,6}\s+\S")
_GRAB_BAG_AND = re.compile(r"\band\b", re.IGNORECASE)
_GRAB_BAG_TWO = re.compile(r"\btwo\b", re.IGNORECASE)


def _grab_bag_title_reasons(title: str) -> list[str]:
    """Deterministic multi-claim title smells (gr561019)."""
    reasons = [
        reason
        for reason, hit in (
            ("and", _GRAB_BAG_AND.search(title)),
            ("two", _GRAB_BAG_TWO.search(title)),
            ("slash", "/" in title),
            (
                "campaign_or_dated",
                CAMPAIGN_RANGE_TITLE.search(title) or _DATE.search(title),
            ),
        )
        if hit
    ]
    return reasons


def _memory_parents(store: Store, ids: list[int]) -> dict[int, list[int]]:
    """Live memory ``part-of`` parents per ref id, ascending."""
    if not ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT l.src_ref_id, l.dst_ref_id FROM links l JOIN refs r "
            "ON r.ref_id = l.dst_ref_id WHERE l.src_ref_id = ANY(%s) "
            "AND l.relation = 'part-of' AND r.kind = 'memory' "
            "AND r.retired_at IS NULL ORDER BY l.src_ref_id, l.dst_ref_id",
            (ids,),
        ).fetchall()
    out: dict[int, list[int]] = {}
    for src, dst in rows:
        out.setdefault(int(src), []).append(int(dst))
    return out


def _grab_bag_known_refs(store: Store, target: int, body: str) -> set[int]:
    """Memories the target already relates to by design (gr827695).

    Its ``part-of`` parents, any linked memory in either direction, and
    every ``me<N>`` handle its body names: a cross-reference is not a
    duplicate claim, so none of them is a split home.
    """
    known = {int(m) for m in _GRAB_BAG_HANDLE.findall(body)}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT dst_ref_id FROM links WHERE src_ref_id = %(t)s "
            "UNION SELECT src_ref_id FROM links WHERE dst_ref_id = %(t)s",
            {"t": target},
        ).fetchall()
    known.update(int(r[0]) for r in rows)
    known.discard(target)
    return known


def _grab_bag_clusters(vectors: list[list[float]]) -> list[list[int]]:
    """Sentence-index groups: single-linkage components under the distance bar."""
    parent = list(range(len(vectors)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(len(vectors)):
        for j in range(i + 1, len(vectors)):
            if _cosine(vectors[i], vectors[j]) < GRAB_BAG_MAX_DISTANCE:
                pi, pj = find(i), find(j)
                if pi != pj:
                    parent[pj] = pi
    groups: dict[int, list[int]] = {}
    for i in range(len(vectors)):
        groups.setdefault(find(i), []).append(i)
    return sorted(groups.values(), key=lambda g: g[0])


def _grab_bag_homes(
    store: Store,
    target: int,
    spans: list[tuple[str, list[int]]],
    vectors: list[list[float]],
    exclude: set[int] | frozenset[int] = frozenset(),
) -> list[dict[str, Any]]:
    """Per sentence span, the nearest other live memory above the floor.

    ``exclude`` drops memories the target already cross-references or hangs
    under (gr827695): the span then lists no home — inconclusive, not owned.

    A home is where the claim's subject already lives (gr674663), so the
    evaluator links it or parents the child on its hub instead of copying
    the claim under the container. One LATERAL ANN probe per span over the
    live card/body vectors of every other live non-DREAM memory — the
    batched filtered-ANN shape of :func:`_top_k_card_neighbours`, so
    :func:`_prepare_filtered_ann` fills each probe's LIMIT past the joins
    (and the memory partial index serves it when built). The probe orders
    by distance alone — HNSW supplies only that ordering, so a second sort
    key would have PostgreSQL sort the whole filtered stream per span —
    and the ``(d, ref_id)`` tie-break runs over the probe's
    :data:`_GRAB_BAG_HOME_PROBE` rows. An ANN probe can miss a valid home
    entirely, so an empty ``homes`` entry is "none found", not "none
    exists": the evaluator treats a miss as inconclusive (gr800411), never
    as proof the container owns the claim. The exact materialized scan this
    replaced re-read every corpus vector per span — seconds a span, past
    ``DETECTOR_DEADLINE_S`` for one firing row. ``hub`` is the home's
    first live ``part-of`` memory parent, None for a root.
    """
    from precis.store._chunks_ops import _ann_route, _prepare_filtered_ann

    if not vectors:
        return []
    with store.pool.connection() as conn:
        # The literal kind predicate lets the planner pick the memory
        # partial HNSW index; it is sound only once the kind fill is
        # proven complete, which is exactly _ann_route's "partial" gate.
        route, _route_kind = _ann_route(conn, "memory", None)
        _prepare_filtered_ann(conn, _GRAB_BAG_HOME_PROBE)
        rows = conn.execute(
            "SELECT q.o, n.ref_id, n.d FROM unnest(%(vs)s::text[]) "
            "WITH ORDINALITY AS q(v, o) CROSS JOIN LATERAL ("
            "SELECT p.ref_id, p.d FROM ("
            "SELECT r.ref_id, ce.vector <=> q.v::vector AS d FROM refs r "
            "JOIN chunks c ON c.ref_id = r.ref_id AND c.retired_at IS NULL "
            "AND c.chunk_kind IN ('card_combined', 'memory_body') "
            "JOIN chunk_embeddings ce ON ce.chunk_id = c.chunk_id "
            "AND ce.status = 'ok' AND ce.vector IS NOT NULL "
            + ("AND ce.kind = 'memory' " if route == "partial" else "")
            + "JOIN embedders em ON em.name = ce.embedder AND em.is_default "
            "WHERE r.kind = 'memory' AND r.retired_at IS NULL "
            "AND r.ref_id <> %(t)s AND NOT EXISTS ("
            "SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
            "WHERE rt.ref_id = r.ref_id AND t.namespace = 'DREAM') "
            "ORDER BY ce.vector <=> q.v::vector LIMIT %(probe)s) p "
            "ORDER BY p.d, p.ref_id LIMIT 1) n "
            "ORDER BY q.o",
            {
                "t": target,
                "probe": _GRAB_BAG_HOME_PROBE,
                # pgvector text form — one text[] binds the whole batch.
                "vs": ["[" + ",".join(map(str, vec)) + "]" for vec in vectors],
            },
        ).fetchall()
    near = [
        (int(ordinal) - 1, int(rid), 1.0 - float(dist))
        for ordinal, rid, dist in rows
        if 1.0 - float(dist) >= max(GRAB_BAG_HOME_MIN_SIMILARITY, GRAB_BAG_HOME_FLOOR)
        and int(rid) not in exclude
    ]
    hubs = _memory_parents(store, sorted({rid for _, rid, _ in near}))
    return [
        {
            "span": spans[index][1],
            "home": f"me{rid}",
            "similarity": round(similarity, 2),
            "hub": next((f"me{p}" for p in hubs.get(rid, [])), None),
        }
        for index, rid, similarity in near
    ]


def _grab_bag_rows(store: Store, ids: list[int]) -> list[tuple[int, str, str, str]]:
    """Pin title and body together without inspecting the review ledger."""
    if not ids:
        return []
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT r.ref_id, r.title, coalesce((SELECT string_agg(c.text, E'\\n' "
            "ORDER BY c.ord, c.chunk_id) FROM chunks c WHERE c.ref_id = r.ref_id "
            "AND c.chunk_kind = 'memory_body' AND c.ord >= 0 "
            "AND c.retired_at IS NULL), ''), precis_target_sha('ref', r.ref_id) "
            "FROM refs r WHERE r.ref_id = ANY(%s) AND r.kind = 'memory' "
            "AND r.retired_at IS NULL AND NOT EXISTS ("
            "SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
            "WHERE rt.ref_id = r.ref_id AND t.namespace = 'DREAM') ORDER BY r.ref_id",
            (ids,),
        ).fetchall()
    return [(int(rid), title, str(body), str(sha)) for rid, title, body, sha in rows]


def grab_bag_candidates(
    store: Store,
    *,
    scan_cap: int = 2000,
    limit: int = 50,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
    not_checked: dict[str, str] | None = None,
) -> list[GardenCandidate]:
    """Grab-bag memories: many independent claims under one title (gr561019).

    Two deterministic legs, either sufficient: a multi-claim title smell, or
    >=4 top-level bullets/headings whose sentence embeddings cluster into >=3
    groups. Sentence vectors are ephemeral default-embedder reads, never
    stored; an unavailable embedder reports ``not_checked`` and resumes the
    scan at the failed body next tick, keeping evidence reproducible.
    ``sentence`` spans pin the exact claim text the evaluator may split —
    the apply door accepts no span outside this evidence. ``homes`` names
    each span's nearest other live memory (:func:`_grab_bag_homes`), so a
    title-leg candidate with spans embeds too: a split proposed without
    homes would copy claims another memory owns (gr674663). The home read
    is an approximate bounded scan, so a span with no listed home is not
    proven container-owned (gr800411).
    """
    from precis.content import stood_down

    if message := stood_down("memory", "grab bag candidates"):
        import logging

        logging.getLogger(__name__).info(message)
        return []

    if limit <= 0 or scan_cap <= 0:
        return []
    key = "grab_bag:memory"
    after = (cursors or {}).get(key, 0)
    window, nxt = _scan_window(
        store,
        "memory",
        after=after,
        size=min(scan_cap, GRAB_BAG_SCAN_CAP),
    )
    parents = _memory_parents(store, window)
    out: list[GardenCandidate] = []
    evaluated_last = after
    for rid, title, body, sha in _grab_bag_rows(store, window):
        reasons = _grab_bag_title_reasons(title)
        items = sum(1 for line in body.splitlines() if _GRAB_BAG_ITEM.match(line))
        spans = list(
            islice(
                _claim_sentences(body, title, min_words=GRAB_BAG_MIN_WORDS),
                GRAB_BAG_SENTENCE_CAP + 1,
            )
        )
        capped = len(spans) > GRAB_BAG_SENTENCE_CAP
        spans = spans[:GRAB_BAG_SENTENCE_CAP]
        clusters: list[list[int]] | None = None
        vectors: list[list[float]] | None = None
        body_leg = items >= GRAB_BAG_MIN_ITEMS and len(spans) >= 2
        if spans and (body_leg or reasons):
            deadline = deadline_at()
            if (
                deadline is not None
                and evaluated_last != after
                and (
                    deadline - time.monotonic()
                    <= GRAB_BAG_EMBED_SECONDS + GRAB_BAG_HOME_RESERVE_SECONDS
                )
            ):
                nxt = evaluated_last
                break
            budget = GRAB_BAG_EMBED_SECONDS
            if deadline is not None:
                budget = min(
                    budget,
                    max(
                        0.001,
                        deadline - time.monotonic() - GRAB_BAG_HOME_RESERVE_SECONDS,
                    ),
                )
            try:
                vectors = call_with_deadline(
                    partial(
                        _restated_embeddings,
                        store,
                        [text for text, _ in spans],
                    ),
                    deadline_s=budget,
                    label="garden:grab_bag:embed",
                )
            except (RuntimeError, ValueError, OSError, ImportError) as exc:
                # DeadlineExceeded inherits TimeoutError/OSError. Resume the
                # scan at this body next tick so evidence stays reproducible.
                if not_checked is not None:
                    not_checked["grab_bag"] = "embedder_unavailable"
                log.info("garden: grab_bag not_checked (%s)", type(exc).__name__)
                nxt = evaluated_last
                break
            if body_leg:
                clusters = _grab_bag_clusters(vectors)
        evaluated_last = rid
        if not reasons and len(clusters or ()) < GRAB_BAG_MIN_CLUSTERS:
            continue
        parent_ids = parents.get(rid, [])
        homes = (
            _grab_bag_homes(
                store,
                rid,
                spans,
                vectors,
                _grab_bag_known_refs(store, rid, body) | set(parent_ids),
            )
            if vectors
            else []
        )
        supporting = _memory_supporting_shas(store, [f"me{p}" for p in parent_ids])
        out.append(
            GardenCandidate(
                detector="grab_bag",
                action="split",
                target_kind="ref",
                target_id=rid,
                title=f"me{rid} carries many claims under one title",
                evidence={
                    "title": title,
                    "title_reasons": reasons,
                    "items": items,
                    "clusters": clusters,
                    "sentences": [{"text": text, "span": span} for text, span in spans],
                    "sentences_capped": capped,
                    "homes": homes,
                    "parents": parent_ids,
                    "supporting_shas": supporting,
                    "content_sha": sha,
                },
                payload={
                    "base_sha": sha,
                    "hub": next(iter(parent_ids), None),
                    "children": None,
                    "parent_fate": None,
                    "match_cap": MEMORY_REVIEW_MATCH_CAP,
                    "matches_capped": False,
                },
            )
        )
        if len(out) >= limit:
            nxt = rid
            break
    if next_cursors is not None:
        next_cursors[key] = nxt
    return out


DRIFT_MATCH_CAP = 20
DRIFT_MEMORY_EXCERPT_CAP = 1200
_DRIFT_SECTION = re.compile(
    r"(?P<path>docs/(?:[\w.-]+/)*[\w.-]+\.(?:md|markdown))"
    r"(?:`?[ \t]*§[ \t]*`?(?P<heading>[^`\n;]+)|[~#](?P<slug>[\w-]+))"
)
_SOURCE_LINE = re.compile(r"(?im)^[ \t]*(?:\*\*)?Source:(?:\*\*)?[^\n]*")
_ENTITY_HANDLE = re.compile(
    r"\b(?:mh[0-9]{1,19}|sk[0-9]{1,19}|md[0-9]{1,19}|"
    r"gr[0-9]{1,19}|td[0-9]{1,19}|ma_[\w-]+|precis-[\w-]+)\b"
)
_STATE_VERB = re.compile(
    r"\b(?:is\s+(?:permanently\s+)?(?:retired|the\s+only|live|open|closed|done)"
    r"|runs|has\s+no)\b",
    re.IGNORECASE,
)
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)|\n[ \t]*\n|\n(?=[ \t]*(?:[-*+]|\d+[.)])\s)")


def _drift_bodies(store: Store, ids: list[int]) -> list[tuple[int, str, str, datetime]]:
    """Pin text, SHA and last touch together; chunk edits need not touch refs."""
    if not ids:
        return []
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT r.ref_id, coalesce(b.body, ''), "
            "precis_target_sha('ref', r.ref_id), "
            "greatest(r.updated_at, b.at, (SELECT max(v.at) FROM revisions v "
            "WHERE v.target_kind = 'ref' AND v.target_id = r.ref_id)) "
            "FROM refs r LEFT JOIN LATERAL ("
            "SELECT string_agg(c.text, E'\\n' ORDER BY c.ord, c.chunk_id) AS body, "
            "max(c.created_at) AS at FROM chunks c WHERE c.ref_id = r.ref_id "
            "AND c.chunk_kind = 'memory_body' AND c.ord >= 0 "
            "AND c.retired_at IS NULL) b ON true "
            "WHERE r.ref_id = ANY(%s) AND r.kind = 'memory' "
            "AND r.retired_at IS NULL AND NOT EXISTS ("
            "SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
            "WHERE rt.ref_id = r.ref_id AND t.namespace = 'DREAM') "
            "ORDER BY r.ref_id",
            (ids,),
        ).fetchall()
    return [(int(rid), str(body), str(sha), at) for rid, body, sha, at in rows]


def _cited_sections(store: Store, rid: int, body: str) -> Iterator[dict[str, Any]]:
    """Read explicit section addresses on outgoing cites edges, bounded per node.

    source_handle is the established link provenance field. A chunk cite can
    instead supply the document address on its ref and a section_path heading.
    No title similarity or inferred source is a citation.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT l.link_id, l.meta->>'source_handle', r.title, "
            "(SELECT i.id_value FROM ref_identifiers i WHERE i.ref_id = r.ref_id "
            "AND i.id_kind = 'cite_key' "
            "ORDER BY i.created_at, i.id_value LIMIT 1), c.section_path "
            "FROM links l JOIN refs r ON r.ref_id = l.dst_ref_id "
            "LEFT JOIN chunks c ON c.chunk_id = l.dst_chunk_id "
            "WHERE l.src_ref_id = %s AND l.relation = 'cites' "
            "ORDER BY l.link_id LIMIT %s",
            (rid, DRIFT_MATCH_CAP + 1),
        ).fetchall()
    for link_id, source, title, slug, section_path in rows:
        pointers = [source, title, slug]
        if section_path:
            pointers.extend(
                f"{address} § {section_path[-1]}"
                for address in (title, slug)
                if address
            )
        for pointer in pointers:
            if not pointer:
                continue
            for match in _DRIFT_SECTION.finditer(pointer):
                yield {
                    "anchor": match.group(),
                    "path": match["path"],
                    "heading": match["heading"] or "#" + match["slug"],
                    "link_id": int(link_id),
                    "cites_capped": len(rows) > DRIFT_MATCH_CAP,
                    # No anchor line locates the claim; extend ref_excerpts' prefix.
                    "memory_excerpt": (body[600:] or body)[-DRIFT_MEMORY_EXCERPT_CAP:],
                }


def _source_sections(store: Store, rid: int, body: str) -> Iterator[dict[str, Any]]:
    for line in _SOURCE_LINE.finditer(body):
        # The supported claim may be beyond the proposer's leading body excerpt.
        preceding = body[: line.start()].rstrip()[-DRIFT_MEMORY_EXCERPT_CAP:]
        memory_excerpt = re.split(r"\n[ \t]*\n", preceding)[-1]
        for match in _DRIFT_SECTION.finditer(line.group()):
            yield {
                "anchor": match.group(),
                "path": match["path"],
                "heading": match["heading"] or "#" + match["slug"],
                "span": [line.start() + match.start(), line.start() + match.end()],
                "context": line.group(),
                "memory_excerpt": memory_excerpt,
            }
    yield from _cited_sections(store, rid, body)


def _state_sentences(body: str) -> Iterator[tuple[int, str]]:
    """Join soft line breaks, preserving offsets and paragraph/list boundaries."""
    start = 0
    for end in _SENTENCE_END.finditer(body):
        if end.group() == "." and re.search(
            r"(?:^|[ \t])\d+$", body[start : end.start()]
        ):
            continue
        yield start, body[start : end.end()].replace("\n", " ")
        start = end.end()
    if start < len(body):
        yield start, body[start:].replace("\n", " ")


def _state_entities(body: str) -> Iterator[dict[str, Any]]:
    """Only handles/explicit repo anchors inside the same state-verb sentence."""
    for offset, text in _state_sentences(body):
        if not _STATE_VERB.search(text):
            continue
        for match in _ENTITY_HANDLE.finditer(text):
            yield {
                "anchor": match.group(),
                "kind": "ref",
                "target": match.group(),
                "span": [
                    offset + match.start(),
                    offset + match.end(),
                ],
                "context": text[max(0, match.start() - 300) : match.end() + 300],
            }
        for match in _MEMORY_ANCHOR.finditer(text):
            kind, target, detail = _anchor_lookup(match)
            if kind not in {"section", "python"}:
                continue
            # Bare dotted prose is too ambiguous for a claim subject. Code
            # spans and explicit file::symbol anchors are intentional handles.
            if kind == "python" and not (
                match["python_path"]
                or match["dotted"]
                or match.group().startswith("main::")
            ):
                continue
            yield {
                "anchor": match.group(),
                "kind": kind,
                "target": target,
                "detail": detail,
                "span": [
                    offset + match.start(),
                    offset + match.end(),
                ],
                "context": text[max(0, match.start() - 300) : match.end() + 300],
            }
        for match in _DRIFT_SECTION.finditer(text):
            if not match["slug"] or "~" not in match.group():
                continue  # Other section spellings were handled above.
            yield {
                "anchor": match.group(),
                "kind": "section",
                "target": match["path"],
                "detail": "#" + match["slug"],
                "span": [
                    offset + match.start(),
                    offset + match.end(),
                ],
                "context": text[max(0, match.start() - 300) : match.end() + 300],
            }


def _drift_candidates(
    store: Store,
    detector: str,
    *,
    scan_cap: int,
    limit: int,
    cursors: dict[str, int] | None,
    next_cursors: dict[str, int] | None,
) -> list[GardenCandidate]:
    if limit <= 0 or scan_cap <= 0:
        return []
    key = f"{detector}:memory"
    window, nxt = _scan_window(
        store, "memory", after=(cursors or {}).get(key, 0), size=scan_cap
    )
    resolver: RepoDriftResolver | None = None
    out: list[GardenCandidate] = []
    for rid, body, sha, touched in _drift_bodies(store, window):
        matches = list(
            islice(
                _source_sections(store, rid, body)
                if detector == "source_drift"
                else _state_entities(body),
                DRIFT_MATCH_CAP + 1,
            )
        )
        changes: list[dict[str, Any]] = []
        unchecked: list[dict[str, Any]] = []
        for match in matches[:DRIFT_MATCH_CAP]:
            if match.get("kind") == "ref":
                result = ref_change(store, match["target"], touched)
                if result["status"] == "not_checked":
                    slug = result.get("slug") if result.get("kind") == "skill" else None
                    if re.fullmatch(r"precis-[\w-]+", match["target"]):
                        slug = match["target"]
                    if isinstance(slug, str) and re.fullmatch(r"[\w-]+", slug):
                        resolver = resolver or RepoDriftResolver()
                        result = {
                            **result,
                            "kind": "skill",
                            "slug": slug,
                            **resolver.document(
                                f"src/precis/data/skills/{slug}.md", touched
                            ),
                        }
                        if result["status"] != "not_checked":
                            result.pop("reason", None)
                            result["basis"] = "committed_skill_document"
            else:
                resolver = resolver or RepoDriftResolver()
                if detector == "source_drift":
                    result = resolver.section(match["path"], match["heading"], touched)
                elif match["kind"] == "section":
                    result = resolver.section(match["target"], match["detail"], touched)
                else:
                    result = resolver.python(match["target"], match["detail"], touched)
            if result["status"] == "changed":
                changes.append({**match, **result})
                unchecked.extend(
                    {**match, "reason": reason}
                    for reason in result.get("not_checked", [])
                )
            elif result["status"] == "not_checked":
                unchecked.append({**match, **result})
        if changes:
            # Commit IDs locate evidence; only claim/source content identifies
            # the question, so unrelated commits cannot reopen its review.
            judged_changes = [
                {
                    key: change[key]
                    for key in (
                        "path",
                        "heading",
                        "kind",
                        "target",
                        "detail",
                        "ref_id",
                        "old_sha",
                        "new_sha",
                        "changes",
                    )
                    if key in change
                }
                for change in changes
            ]
            evidence_sha = hashlib.sha256(
                json.dumps(
                    {"memory_sha": sha, "changes": judged_changes}, sort_keys=True
                ).encode("utf-8")
            ).hexdigest()
            out.append(
                GardenCandidate(
                    detector=detector,
                    action="rewrite",
                    target_kind="ref",
                    target_id=rid,
                    title=f"me{rid} cites changed sources"
                    if detector == "source_drift"
                    else f"me{rid} states claims about changed entities",
                    evidence={
                        "changes": changes,
                        "content_sha": sha,
                        "memory_touched_at": touched.isoformat(),
                    },
                    payload={
                        "base_sha": sha,
                        "evidence_sha": evidence_sha,
                        "ops": [
                            {"find": m["anchor"], "text": None, "span": m["span"]}
                            for m in changes
                            if "span" in m
                        ],
                        "not_checked": unchecked,
                        "matches_capped": len(matches) > DRIFT_MATCH_CAP
                        or any(m.get("cites_capped") for m in matches),
                        "match_cap": DRIFT_MATCH_CAP,
                    },
                )
            )
        if len(out) >= limit:
            nxt = rid
            break
    if next_cursors is not None:
        next_cursors[key] = nxt
    return out


def source_drift_candidates(
    store: Store,
    *,
    scan_cap: int = 2000,
    limit: int = 50,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
) -> list[GardenCandidate]:
    """Compare cited section chunks before memory touch with pinned main.

    Source lines and cites edges name docs sections; both section hashes and
    new text go to the evaluator, which decides whether the claim agrees.
    The dispatcher enforces the deadline. Only verified changes are findings;
    missing baselines accompany them as not_checked, never standalone drift.
    """
    from precis.content import stood_down

    if message := stood_down("memory", "source drift candidates"):
        import logging

        logging.getLogger(__name__).info(message)
        return []

    return _drift_candidates(
        store,
        "source_drift",
        scan_cap=scan_cap,
        limit=limit,
        cursors=cursors,
        next_cursors=next_cursors,
    )


def entity_claim_stale_candidates(
    store: Store,
    *,
    scan_cap: int = 2000,
    limit: int = 50,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
) -> list[GardenCandidate]:
    """Bound state-sentence entity checks to recorded post-touch changes.

    Content, STATUS and machine-role evidence remain distinct. Repo sections,
    symbols and file-backed skills use committed snapshots; DB refs require
    recorded history. No model, writes or apply; the dispatcher owns deadlines.
    """
    from precis.content import stood_down

    if message := stood_down("memory", "entity claim stale candidates"):
        import logging

        logging.getLogger(__name__).info(message)
        return []

    return _drift_candidates(
        store,
        "entity_claim_stale",
        scan_cap=scan_cap,
        limit=limit,
        cursors=cursors,
        next_cursors=next_cursors,
    )


# ---------------------------------------------------------------------------
# host_facts — host role/status claims in memory prose belong on the ref (gr560767)
# ---------------------------------------------------------------------------

#: Per-candidate bound on matched host sentences (one memory can name
#: several hosts); the ops list is the allow-list the reviewed apply door
#: re-verifies, so it cannot grow without bound.
HOST_FACTS_MATCH_CAP = 20

#: Host state predicates. A census hostname plus one of these in one
#: sentence is a current-state claim — the one-fact-one-ref rule's target.
#: Broad on purpose: the evaluator gate filters domain collisions (a
#: "forge" metalworking sentence carries no host claim); narrowing
#: here would hide real host state words.
_HOST_STATE_VERB = re.compile(
    r"\b(?:"
    r"retired|decommissioned|rejoin\w*|join\w*|left|migrat\w*|replac\w*|reviv\w*"
    r"|offline|online|live|down|gone|dead|active|quiet"
    r"|compute|gpu|worker|storage|database|serving|hosting|heartbeat"
    r")\b",
    re.IGNORECASE,
)

#: A sentence already carrying a machine handle or an ISO date is a dated
#: event (or this pass's own rewrite output), not a current-state claim —
#: the scan must never re-flag its own work.
_HOST_FACTS_DATED = re.compile(r"\b(?:ma_[\w-]+|mh\d+|20\d{2}-\d{2}(?:-\d{2})?)\b")


def _machine_hosts(store: Store) -> list[dict[str, Any]]:
    """Live ``machine`` refs — the census prose is matched against.

    ``meta.host`` is matched as a whole word, so ``ma_forge`` and
    ``forged`` never match ``forge``. Facts stay read-only here; the
    census refresh (``put(kind='machine', mode='sync')`` plus hand-added
    hosts) is the operator's step before this pass runs.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT r.ref_id, r.meta, r.updated_at, "
            "(SELECT i.id_value FROM ref_identifiers i WHERE i.ref_id = r.ref_id "
            "AND i.id_kind = 'cite_key' "
            "ORDER BY i.created_at, i.id_value LIMIT 1) "
            "FROM refs r WHERE r.kind = 'machine' AND r.retired_at IS NULL "
            "ORDER BY r.ref_id"
        ).fetchall()
    out: list[dict[str, Any]] = []
    for rid, meta, updated, slug in rows:
        meta = meta or {}
        host = str(meta.get("host") or "").strip()
        if not host:
            continue
        out.append(
            {
                "ref_id": int(rid),
                "host": host,
                "handle": try_format("machine", int(rid)) or f"ma_{slug}",
                "role": meta.get("role"),
                "ref_updated_at": updated,
                "pattern": re.compile(
                    rf"(?<![\w-]){re.escape(host)}(?![\w-])", re.IGNORECASE
                ),
            }
        )
    return out


def host_facts_candidates(
    store: Store,
    *,
    scan_cap: int = 2000,
    limit: int = 50,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
) -> list[GardenCandidate]:
    """Host role/status claims in memory prose belong on the machine ref (gr560767).

    One candidate per live memory carrying every sentence that names a
    census host (a live ``machine`` ref) with a state verb and neither an
    ISO date nor a machine handle — those are current-state claims; dated
    events and handle-bearing sentences are records and stay untouched.
    Each matched sentence is an anchored rewrite op (``text=None``: the
    evaluator writes the dated-event-plus-handle replacement). For hosts
    whose ref fact is older than the memory, ``payload.machine_put`` names
    the ``put(kind='machine', id='<host>', args={'role': …})`` that moves
    the verified fact onto the ref. The reviewed rewrite door re-runs this
    predicate before applying.
    """
    from precis.content import stood_down

    if message := stood_down("memory", "host facts candidates"):
        import logging

        logging.getLogger(__name__).info(message)
        return []

    if limit <= 0 or scan_cap <= 0:
        return []
    machines = _machine_hosts(store)
    if not machines:
        return []
    key = "host_facts:memory"
    window, nxt = _scan_window(
        store, "memory", after=(cursors or {}).get(key, 0), size=scan_cap
    )
    out: list[GardenCandidate] = []
    for rid, body, sha, touched in _drift_bodies(store, window):
        sentences = list(_claim_sentences(body, "", min_words=3))
        matches: list[tuple[dict[str, Any], str, list[int]]] = []
        capped = False
        for machine in machines:
            for text, span in sentences:
                if len(matches) >= HOST_FACTS_MATCH_CAP:
                    capped = True
                    break
                if machine["pattern"].search(text) is None:
                    continue
                if not _HOST_STATE_VERB.search(text):
                    continue
                if _HOST_FACTS_DATED.search(text):
                    continue  # a dated event or already handle-bearing
                matches.append((machine, text, span))
            if capped:
                break
        if not matches:
            continue
        hosts_evidence: list[dict[str, Any]] = []
        ops: list[dict[str, Any]] = []
        machine_put: list[dict[str, Any]] = []
        by_host: dict[int, dict[str, Any]] = {}
        for machine, text, span in matches:
            entry = by_host.get(machine["ref_id"])
            if entry is None:
                updated = machine["ref_updated_at"]
                entry = {
                    "host": machine["host"],
                    "handle": machine["handle"],
                    "ref_id": machine["ref_id"],
                    "role": machine["role"],
                    "ref_updated_at": updated.isoformat() if updated else None,
                    "memory_touched": touched.isoformat() if touched else None,
                    "newer_than_ref": bool(
                        updated is not None
                        and touched is not None
                        and touched > updated
                    ),
                    "sentences": [],
                }
                by_host[machine["ref_id"]] = entry
                hosts_evidence.append(entry)
                if entry["newer_than_ref"]:
                    machine_put.append(
                        {
                            "id": machine["host"],
                            "args": {"role": None},
                            "why": (
                                "the memory is newer than the ref's fact — "
                                "fill role from the verified current truth"
                            ),
                        }
                    )
            entry["sentences"].append(
                {
                    "text": text,
                    "span": span,
                    "context": body[max(0, span[0] - 300) : span[1] + 300],
                }
            )
            ops.append({"find": text, "text": None, "span": span})
        evidence_sha = hashlib.sha256(
            json.dumps(hosts_evidence, ensure_ascii=False, sort_keys=True).encode(
                "utf-8"
            )
        ).hexdigest()[:16]
        payload: dict[str, Any] = {
            "base_sha": sha,
            "ops": ops,
            "evidence_sha": evidence_sha,
            "matches_capped": capped,
        }
        if machine_put:
            payload["machine_put"] = machine_put
        out.append(
            GardenCandidate(
                detector="host_facts",
                action="rewrite",
                target_kind="ref",
                target_id=rid,
                title=f"me{rid} states a host's role/status in prose",
                evidence={"hosts": hosts_evidence, "content_sha": sha},
                payload=payload,
            )
        )
        if len(out) >= limit:
            nxt = rid
            break
    if next_cursors is not None:
        next_cursors[key] = nxt
    return out


# ---------------------------------------------------------------------------
# griped — a reader's project:memory gripe is a replayable test (gr561873)
# ---------------------------------------------------------------------------

#: A live ``project:memory`` gripe carrying none of these STATUS values is
#: open for the detector — the fixer only replays complaints a reader still
#: waits on (mirrors the gripe kind's open-listing exclusion — ``held`` is
#: the friction holding lane, gr764123: queued for the grouping sweep, not
#: for the gardener).
_GRIPED_CLOSED_STATUS = ("done", "wontfix", "parked", "held")

#: Hit depth a route replay records per recorded search — the same index-view
#: page the reader ranked off.
ROUTE_REPLAY_K = 8

#: Per-candidate evidence bounds: named memories, entity refs and the
#: sentence-grain rewrite ops the evaluator may resolve.
GRIPED_MENTION_CAP = 16
GRIPED_ENTITY_CAP = 16
GRIPED_OP_CAP = 40
GRIPED_STORY_CHARS = 1500
GRIPED_TITLE_CHARS = 160

#: Upper bound on open ``project:memory`` gripes read per windowed or
#: targeted pass — far above any realistic backlog; the dispatcher deadline
#: owns the wall clock either way.
GRIPED_OPEN_SCAN = 500


def _open_gripe_ids(store: Store, *, before: int, after: int, size: int) -> list[int]:
    """Open ``project:memory`` gripe ids in (``after``, ``before``) — a
    ``0`` bound is open-ended — newest first (gr657257: the gardener
    works the freshest complaint first)."""
    with store.pool.connection() as conn:
        return [
            int(r[0])
            for r in conn.execute(
                "SELECT r.ref_id FROM refs r WHERE r.kind = 'gripe' "
                "AND r.retired_at IS NULL AND (%s = 0 OR r.ref_id < %s) "
                "AND r.ref_id > %s "
                "AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t "
                "  USING (tag_id) WHERE rt.ref_id = r.ref_id "
                "  AND t.namespace = 'OPEN' AND t.value = 'project:memory') "
                "AND NOT EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t "
                "  USING (tag_id) WHERE rt.ref_id = r.ref_id "
                "  AND t.namespace = 'STATUS' AND t.value = ANY(%s)) "
                "ORDER BY r.ref_id DESC LIMIT %s",
                (before, before, after, list(_GRIPED_CLOSED_STATUS), size),
            ).fetchall()
        ]


def _griped_window(store: Store, *, before: int, size: int) -> tuple[list[int], int]:
    """Open ``project:memory`` gripe ids below ``before`` (``0``: no bound),
    newest first, and the cursor to save — the window's last (oldest) id,
    or ``0`` when it reached the end and the next run starts again at the
    newest."""
    ids = _open_gripe_ids(store, before=before, after=0, size=size)
    return ids, (ids[-1] if len(ids) >= size else 0)


def _gripe_story(
    store: Store, ids: list[int]
) -> dict[int, tuple[str, str, dict[str, Any]]]:
    """``{gripe: (title, story, meta)}`` — body plus comments in chunk
    order (the reader's whole filing) and meta (``meta.route`` lives
    there). Content drift is covered by the story text itself, so no
    separate sha rides along."""
    if not ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT r.ref_id, r.title, r.meta, "
            "coalesce((SELECT string_agg(c.text, E'\\n' ORDER BY c.ord, "
            "  c.chunk_id) FROM chunks c WHERE c.ref_id = r.ref_id "
            "  AND c.chunk_kind IN ('gripe_body', 'gripe_comment') "
            "  AND c.retired_at IS NULL), '') "
            "FROM refs r WHERE r.ref_id = ANY(%s) AND r.kind = 'gripe' "
            "AND r.retired_at IS NULL ORDER BY r.ref_id",
            (list(ids),),
        ).fetchall()
    return {int(r[0]): (str(r[1] or ""), str(r[3] or ""), r[2] or {}) for r in rows}


def _live_ref_rows(store: Store, ids: list[int]) -> dict[int, tuple[str, str]]:
    """``{ref_id: (kind, title)}`` for the given live refs."""
    if not ids:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id, kind, title FROM refs "
            "WHERE ref_id = ANY(%s) AND retired_at IS NULL",
            (list(ids),),
        ).fetchall()
    return {int(r[0]): (str(r[1]), str(r[2] or "")) for r in rows}


#: The explicit fix marker (gr682861): ``fix: me<N> (<what is wrong>)`` on a
#: line of its own (a list bullet may lead it), in the gripe's body or any
#: comment. The parenthesised reason is required and may nest one level of
#: parentheses; a second marker on the line voids it. ``gr``/``td`` targets
#: parse too — the ``griped`` detector mints for ``me`` only.
_FIX_MARKER = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?fix:[ \t]*(me|gr|td)([0-9]{1,18})[ \t]*"
    r"\(((?:[^()\n]|\([^()\n]*\))*)\)[ \t\r]*$",
    re.IGNORECASE | re.MULTILINE,
)


def fix_markers(story: str) -> list[tuple[str, int, str]]:
    """``(kind prefix, id, reason)`` per fix-marker line, in story order."""
    return [
        (m.group(1).lower(), int(m.group(2)), reason)
        for m in _FIX_MARKER.finditer(story)
        if (reason := " ".join(m.group(3).split()))
    ]


def _marked_memories(story: str) -> dict[int, str]:
    """``{memory ref_id: reason}`` from the story's ``fix: me<N> (…)``
    lines — one entry per memory, repeated markers joining their distinct
    reasons in story order."""
    reasons: dict[int, list[str]] = {}
    for prefix, pk, reason in fix_markers(story):
        if prefix == "me" and reason not in reasons.setdefault(pk, []):
            reasons[pk].append(reason)
    return {pk: "; ".join(found) for pk, found in reasons.items()}


def _story_refs(
    store: Store, story: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``(memories, entities)`` — live refs the story's handles resolve to,
    memory kind first, everything else second (a machine/skill/python/md
    ref the claims name). Chunk handles resolve through their owning ref.
    Marked memories (:func:`_marked_memories`) survive the mention cap."""
    parsed = {
        (p[0], p[1], p[2])
        for m in _MEMORY_HANDLE.finditer(story)
        if (p := parse_handle(m.group())) is not None and p[2] <= 9223372036854775807
    }
    marked = _marked_memories(story)
    parsed |= {("memory", False, pk) for pk in marked}
    record_ids = [pk for _k, chunk, pk in parsed if not chunk]
    rows = _live_ref_rows(store, record_ids)
    owners: dict[int, tuple[int, str]] = {}
    chunk_ids = [pk for _k, chunk, pk in parsed if chunk]
    if chunk_ids:
        with store.pool.connection() as conn:
            owners = {
                int(c): (int(r), str(k))
                for c, r, k in conn.execute(
                    "SELECT c.chunk_id, r.ref_id, r.kind FROM chunks c "
                    "JOIN refs r USING (ref_id) WHERE c.chunk_id = ANY(%s) "
                    "AND r.retired_at IS NULL",
                    (chunk_ids,),
                ).fetchall()
            }
    seen: dict[int, dict[str, Any]] = {}
    for kind, is_chunk, pk in parsed:
        if is_chunk:
            owner = owners.get(pk)
            if owner is None:
                continue
            ref_id, ref_kind = owner
            title = _live_ref_rows(store, [ref_id]).get(ref_id, (ref_kind, ""))[1]
        else:
            if pk not in rows:
                continue
            ref_id, (ref_kind, title) = pk, rows[pk]
        seen.setdefault(
            ref_id,
            {
                "handle": try_format(ref_kind, ref_id) or f"{ref_kind}:{ref_id}",
                "ref_id": ref_id,
                "kind": ref_kind,
                "title": title,
            },
        )
    refs = sorted(seen.values(), key=lambda r: int(r["ref_id"]))
    memories = sorted(
        sorted(
            (r for r in refs if r["kind"] == "memory"),
            key=lambda r: int(r["ref_id"]) not in marked,
        )[:GRIPED_MENTION_CAP],
        key=lambda r: int(r["ref_id"]),
    )
    entities = [r for r in refs if r["kind"] != "memory"][:GRIPED_ENTITY_CAP]
    return memories, entities


def _handle_ref_id(value: Any) -> int | None:
    """A ``get`` call's recorded ``id`` (``me123``, ``memory:me123[~…]``) →
    its record ref_id, or ``None`` when it names no record handle."""
    if not isinstance(value, str):
        return None
    token = value.strip().split("~", 1)[0]
    match = _MEMORY_HANDLE.search(token)
    if match is None:
        return None
    parsed = parse_handle(match.group())
    return int(parsed[2]) if parsed is not None and not parsed[1] else None


def _replay_handler(store: Store) -> Any:
    """The memory search handler with no embedder wired — the replay is the
    lexical leg only, deterministic and read-only (the salience bump and
    trace row live in ``_search_inner``, not ``_best_body_hits``)."""
    from precis.content import stood_down

    if message := stood_down("memory", "replay handler"):
        from precis.errors import Unsupported

        raise Unsupported(
            message, next="retry after this feature moves to the new layout"
        )

    from precis.dispatch import Hub
    from precis.handlers.memory import MemoryHandler

    return MemoryHandler(hub=Hub(store=store))


def _replay_hits(
    store: Store,
    q: str,
    *,
    tags: list[str] | None,
    mode: str | None,
    scope: str | None,
    k: int,
    handler: Any,
) -> list[dict[str, Any]]:
    """One recorded query's ranked memory hits — the index view's own call
    (``hard_cut`` + fused rerank, which needs a vector and so stays lexical
    here) minus its render and bookkeeping."""
    from precis.content import stood_down

    if message := stood_down("memory", "replay hits"):
        import logging

        logging.getLogger(__name__).info(message)
        return []

    from precis.store import Tag
    from precis.utils.memory_rulings import hidden_ids

    hits, _total, _fold = handler._best_body_hits(
        q,
        Tag.normalize_filter(tags, kind="memory"),
        k,
        page=1,
        mode=mode,
        exclude_ref_ids=sorted(hidden_ids(store)),
        chunk_scope=scope,
        hard_cut=True,
        rerank=True,
    )
    return [
        {
            "rank": i,
            "ref_id": int(ref.id),
            "handle": try_format("memory", ref.id) or f"memory:{ref.id}",
            "title": str(ref.title or ""),
        }
        for i, (_block, ref, _rank) in enumerate(hits, 1)
    ]


def route_replay(
    store: Store, route: Any, *, k: int = ROUTE_REPLAY_K
) -> list[dict[str, Any]]:
    """Replay a ``project:memory`` gripe's recorded route, read-only and
    deterministic (no model, no embedder, no ledger or salience writes).

    Each ``search`` row re-runs its recorded ``q`` (plus ``tags``/``mode``/
    ``scope`` when the masked sample kept them) and records the top-``k``
    hits — a goal node's rank is its position there, "what outranks it" the
    hits above. Each ``get`` row records whether the named handle still
    resolves to a live ref. A row the sample cannot drive (no ``q``, a
    rejected arg) reports ``not_replayed`` with the reason.
    """
    from precis.content import stood_down

    if message := stood_down("memory", "route replay"):
        import logging

        logging.getLogger(__name__).info(message)
        return []

    out: list[dict[str, Any]] = []
    handler = None
    for row in route or []:
        if not isinstance(row, dict):
            continue
        verb = str(row.get("verb") or "")
        sample = row.get("arg_sample")
        sample = sample if isinstance(sample, dict) else {}
        seq = row.get("seq")
        if verb == "search":
            entry: dict[str, Any] = {"seq": seq, "verb": "search", "q": sample.get("q")}
            tags = sample.get("tags")
            if isinstance(tags, list) and all(isinstance(t, str) for t in tags):
                entry["tags"] = tags
            if isinstance(sample.get("mode"), str):
                entry["mode"] = sample["mode"]
            if isinstance(sample.get("scope"), str):
                entry["scope"] = sample["scope"]
            q = entry["q"]
            if not isinstance(q, str) or not q.strip():
                entry["not_replayed"] = "no recorded query"
            else:
                if handler is None:
                    handler = _replay_handler(store)
                try:
                    entry["hits"] = _replay_hits(
                        store,
                        q,
                        tags=entry.get("tags"),
                        mode=entry.get("mode"),
                        scope=entry.get("scope"),
                        k=k,
                        handler=handler,
                    )
                except Exception as exc:
                    entry["not_replayed"] = f"{type(exc).__name__}: {exc}"
            out.append(entry)
        elif verb == "get":
            entry = {"seq": seq, "verb": "get", "id": sample.get("id")}
            rid = _handle_ref_id(entry["id"])
            if rid is not None:
                entry["ref_id"] = rid
                entry["resolves"] = rid in _live_ref_rows(store, [rid])
            else:
                entry["resolves"] = False
            out.append(entry)
    return out


def _griped_for_gripe(
    store: Store,
    gid: int,
    title: str,
    story: str,
    meta: dict[str, Any],
    *,
    only_memory: int | None = None,
) -> list[GardenCandidate]:
    """One ``rewrite`` candidate per live memory an open ``project:memory``
    gripe marks with a ``fix: me<N> (<reason>)`` line (gr682861;
    :data:`_FIX_MARKER`). A bare handle in prose is context, never an ask:
    it rides along as evidence and mints nothing. ``only_memory``
    restricts which target a candidate lands on — evidence always lists
    every named memory, so an apply re-check re-derives the identical pin.
    A complaint naming live memories with no marker is logged, so a human
    can add one: mentions that minted before the marker get no backfill.

    The candidate is the whole complaint pinned at once: story, named
    memories and entity refs, ``meta.route``, the deterministic replay and
    every named memory's content sha. ``payload.ops`` is the sentence-grain
    allow-list the evaluator resolves — same contract as the other memory
    rewrites, models supply replacement text only.
    """
    memories, entities = _story_refs(store, story)
    marked = _marked_memories(story)
    if not any(int(m["ref_id"]) in marked for m in memories):
        if memories and only_memory is None:
            log.info(
                "garden: griped gr%s names %s with no 'fix: me<N> (<reason>)' "
                "line — no candidate",
                gid,
                ", ".join(str(m["handle"]) for m in memories),
            )
        return []
    route = meta.get("route")
    route = route if isinstance(route, list) else []
    replay = route_replay(store, route)
    mem_ids = [int(m["ref_id"]) for m in memories]
    shas = _ref_shas(store, mem_ids)
    bodies = {rid: b for rid, b, _sha in _memory_bodies(store, mem_ids)}
    listed = [
        {
            "handle": m["handle"],
            "ref_id": m["ref_id"],
            "title": m["title"],
            "sha": shas.get(m["ref_id"]),
        }
        | ({"reason": marked[m["ref_id"]]} if m["ref_id"] in marked else {})
        for m in memories
    ]
    for entry in replay:
        hits = entry.get("hits")
        if hits is not None:
            entry["ranks"] = {
                m["handle"]: next(
                    (h["rank"] for h in hits if h["ref_id"] == m["ref_id"]), None
                )
                for m in memories
            }
    common: dict[str, Any] = {
        "gripe": gid,
        "gripe_handle": f"gr{gid}",
        "gripe_title": title,
        "story": story[:GRIPED_STORY_CHARS],
        "memories": listed,
        "entities": entities,
        "route": route,
        "replay": replay,
        "supporting_shas": {
            m["handle"]: shas[m["ref_id"]] for m in memories if m["ref_id"] in shas
        },
    }
    evidence_sha = hashlib.sha256(
        json.dumps(common, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]
    targets = [
        m
        for m in memories
        if int(m["ref_id"]) in marked
        and (only_memory is None or int(m["ref_id"]) == only_memory)
    ]
    out: list[GardenCandidate] = []
    for m in targets:
        rid = int(m["ref_id"])
        body = bodies.get(rid)
        if body is None:
            # DREAM memories stay in the merge lane: no rewrite recheck can
            # re-derive this candidate, so it must never reach an apply door.
            continue
        ops = [
            {"find": sentence, "text": None, "span": span}
            for sentence, span in islice(
                _claim_sentences(body, str(m["title"])), GRIPED_OP_CAP
            )
        ]
        out.append(
            GardenCandidate(
                detector="griped",
                action="rewrite",
                target_kind="ref",
                target_id=rid,
                title=f"gr{gid} marks me{rid} for a fix: {marked[rid]}"[
                    :GRIPED_TITLE_CHARS
                ],
                evidence={
                    **common,
                    "content_sha": shas.get(rid),
                    "reason": marked[rid],
                },
                payload={
                    "base_sha": shas.get(rid),
                    "ops": ops,
                    "gripe": gid,
                    "evidence_sha": evidence_sha,
                },
            )
        )
    return out


def _griped_memory_target(
    store: Store,
    saved: dict[str, int],
    *,
    scan_cap: int,
    limit: int,
) -> list[GardenCandidate]:
    """Apply re-check mode: ``griped:memory`` windows memory ref ids and
    ``griped:gripe`` pins the story — re-emit the exact candidate for one
    (gripe, memory) pair so a proposal's evidence can be compared."""
    window, _nxt = _scan_window(
        store, "memory", after=saved["griped:memory"], size=scan_cap
    )
    only_gripe = saved.get("griped:gripe")
    gids, _nxt = _griped_window(store, before=0, size=GRIPED_OPEN_SCAN)
    stories = _gripe_story(store, gids)
    out: list[GardenCandidate] = []
    for gid in gids:
        row = stories.get(gid)
        if row is None or (only_gripe is not None and gid != only_gripe):
            continue
        for rid in window:
            if memory_handle_mentions(row[1], f"me{rid}"):
                out.extend(_griped_for_gripe(store, gid, *row, only_memory=rid))
                if len(out) >= limit:
                    return out[:limit]
    return out


#: Cursor key of the high-water mark beside the low-water ``griped:gripe``
#: cursor (gr657257): a descending scan needs both ends of the already-seen
#: band, or a complaint filed mid-sweep sits above the cursor until the
#: wraparound — waiting a whole sweep in violation of newest-first.
_GRIPED_HI_KEY = "griped:gripe:hi"


def griped_candidates(
    store: Store,
    *,
    scan_cap: int = 2000,
    limit: int = 50,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
) -> list[GardenCandidate]:
    """Open ``project:memory`` gripes marking live memories with a
    ``fix: me<N> (<reason>)`` line → one candidate per (gripe, memory).
    Read-only: the route replay runs the recorded searches lexically and
    pins every named memory's sha.

    Newest complaint first (gr657257). The unseen set is two bands —
    complaints filed since the sweep's newest (ids above the
    :data:`_GRIPED_HI_KEY` mark), then the continuing window below the
    ``griped:gripe`` low-water cursor — already in global newest-first
    order, so a complaint filed mid-sweep heads the next pass instead of
    waiting for wraparound. A ``griped:memory`` cursor switches to the
    apply re-check's targeted mode (:func:`_griped_memory_target`)."""
    from precis.content import stood_down

    if message := stood_down("memory", "griped candidates"):
        import logging

        logging.getLogger(__name__).info(message)
        return []

    if limit <= 0 or scan_cap <= 0:
        return []
    saved = cursors or {}
    if "griped:memory" in saved:
        return _griped_memory_target(store, saved, scan_cap=scan_cap, limit=limit)
    key = "griped:gripe"
    lo = saved.get(key, 0)
    hi = saved.get(_GRIPED_HI_KEY, 0) if lo else 0
    out: list[GardenCandidate] = []
    nxt = lo
    stopped = False
    old_hi = hi
    new_ids = _open_gripe_ids(store, before=0, after=hi, size=scan_cap) if hi else []
    if new_ids:
        hi = new_ids[0]
        stories = _gripe_story(store, new_ids)
        for gid in new_ids:
            row = stories.get(gid)
            if row is not None:
                out.extend(_griped_for_gripe(store, gid, *row))
            if len(out) >= limit:
                # The unprocessed tail folds into the below-window: ids
                # under ``gid`` are unseen again next pass (a decided band
                # in between is re-scanned once, then left behind).
                nxt = gid
                stopped = True
                break
    if (
        not stopped
        and new_ids
        and len(new_ids) >= scan_cap
        and _open_gripe_ids(store, before=new_ids[-1], after=old_hi, size=1)
    ):
        # The new band filled the scan with ids still unseen between the
        # old mark and its oldest id: the low-water cursor drops to that
        # id rather than staying at ``lo`` (which would skip them).
        nxt = new_ids[-1]
        stopped = True
    if not stopped and len(new_ids) < scan_cap:
        window, nxt = _griped_window(
            store, before=lo, size=max(1, scan_cap - len(new_ids))
        )
        if lo == 0 and window:
            hi = max(hi, window[0])
        stories = _gripe_story(store, window)
        for gid in window:
            row = stories.get(gid)
            if row is not None:
                out.extend(_griped_for_gripe(store, gid, *row))
            if len(out) >= limit:
                nxt = gid
                break
    if next_cursors is not None:
        next_cursors[key] = nxt
        # A wrapped sweep rescans from the newest — the mark resets with it.
        next_cursors[_GRIPED_HI_KEY] = hi if nxt else 0
    return out[:limit]


def _kind_count(store: Store, kind: str) -> int:
    return store.count_refs(kind=kind)


def dup_window_size(n_live: int, scan_cap: int) -> int:
    """Refs per run the dup scan takes from one kind: each window ref is
    compared with every live ref of its kind, so the window shrinks as
    the kind grows to keep the comparisons at ``scan_cap**2`` — the
    cost of the old 2000-by-2000 window. Never below 1 or above
    ``scan_cap``."""
    if n_live <= 0:
        return scan_cap
    return max(1, min(scan_cap, (scan_cap * scan_cap) // n_live))


def _dup_embedding_pairs(
    store: Store,
    kind: str,
    window: list[int],
    *,
    max_distance: float,
    limit: int,
) -> list[tuple[int, int, float]]:
    """``(a, b, distance)`` for window refs ``a`` whose nearest same-kind
    neighbour ``b`` (any live ref of the kind) sits inside
    ``max_distance``. Vectors: :data:`DUP_VECTOR_CHUNK` for the kind —
    the body for memory, the card elsewhere. The neighbour set is a
    MATERIALIZED CTE, so each lookup is an exact scan of the kind, not a
    filtered HNSW probe that under-fills."""
    chunk_kind = DUP_VECTOR_CHUNK.get(kind, "card_combined")
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            WITH kind_vecs AS MATERIALIZED (
              SELECT DISTINCT ON (r.ref_id) r.ref_id, ce.vector
                FROM refs r
                JOIN chunks c ON c.ref_id = r.ref_id
                             AND c.chunk_kind = %(ck)s
                             AND c.retired_at IS NULL
                JOIN chunk_embeddings ce ON ce.chunk_id = c.chunk_id
                                        AND ce.status = 'ok'
                                        AND ce.vector IS NOT NULL
                JOIN embedders em ON em.name = ce.embedder AND em.is_default
               WHERE r.retired_at IS NULL AND r.kind = %(kind)s
               ORDER BY r.ref_id, c.ord
            )
            SELECT a.ref_id, b.ref_id, a.vector <=> b.vector AS dist
              FROM kind_vecs a
              JOIN LATERAL (
                SELECT b.ref_id, b.vector
                  FROM kind_vecs b
                 WHERE b.ref_id <> a.ref_id
                 ORDER BY b.vector <=> a.vector
                 LIMIT 5
              ) b ON TRUE
             WHERE a.ref_id = ANY(%(win)s)
               AND a.vector <=> b.vector < %(max_d)s
             ORDER BY dist
             LIMIT %(n)s
            """,
            {
                "ck": chunk_kind,
                "kind": kind,
                "win": window,
                "max_d": max_distance,
                "n": limit * 2,  # each pair can surface from both ends
            },
        ).fetchall()
    return [(int(a), int(b), float(d)) for a, b, d in rows]


def _memory_body_twins(store: Store, window: list[int]) -> list[tuple[int, int]]:
    """``(a, b)`` live memory pairs, ``a`` in the window, whose
    ``memory_body`` text is byte-identical (md5 over the body chunks in
    ``ord`` order) — the body-hash leg."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "WITH h AS ("
            "  SELECT c.ref_id, md5(string_agg(c.text, E'\\n' ORDER BY c.ord)) AS sha"
            "    FROM chunks c JOIN refs r ON r.ref_id = c.ref_id"
            "   WHERE r.kind = 'memory' AND r.retired_at IS NULL"
            "     AND c.chunk_kind = 'memory_body' AND c.retired_at IS NULL"
            "     AND c.ord >= 0"
            "   GROUP BY c.ref_id) "
            "SELECT a.ref_id, b.ref_id FROM h a "
            "JOIN h b ON b.sha = a.sha AND b.ref_id <> a.ref_id "
            "WHERE a.ref_id = ANY(%(win)s) ORDER BY a.ref_id, b.ref_id",
            {"win": window},
        ).fetchall()
    return [(int(a), int(b)) for a, b in rows]


def _lexical_pairs(
    store: Store, kind: str, window: list[int]
) -> dict[tuple[int, int], list[str]]:
    """``{(lo, hi): shared normalized terms}`` for same-kind pairs sharing
    a name/alias term, at least one of them in the window."""
    with store.pool.connection() as conn:
        ref_rows = conn.execute(
            "SELECT ref_id, title, meta FROM refs "
            "WHERE retired_at IS NULL AND kind = %s ORDER BY ref_id",
            (kind,),
        ).fetchall()
    in_window = set(window)
    term_index: dict[str, list[int]] = {}
    for rid, title, meta in ref_rows:
        for term in _ref_terms(meta or {}, str(title or "")):
            term_index.setdefault(term, []).append(int(rid))
    out: dict[tuple[int, int], list[str]] = {}
    for term, rids in term_index.items():
        if len(rids) < 2:
            continue
        for i, a in enumerate(rids):
            for b in rids[i + 1 :]:
                if a in in_window or b in in_window:
                    out.setdefault((a, b), []).append(term)
    return out


def _ref_shas(store: Store, ids: list[int]) -> dict[int, str]:
    """``{ref_id: precis_target_sha('ref', id)}`` for the given live refs —
    the per-endpoint pin a proposal carries so apply can tell the graph
    moved (review finding: a merge may apply only while both endpoints
    are the refs the judge saw)."""
    if not ids:
        return {}
    with store.pool.connection() as conn:
        return {
            int(r[0]): str(r[1])
            for r in conn.execute(
                "SELECT ref_id, precis_target_sha('ref', ref_id) "
                "FROM refs WHERE ref_id = ANY(%s)",
                (sorted(set(ids)),),
            ).fetchall()
            if r[1] is not None
        }


def _pair_vector_distance(store: Store, kind: str, a: int, b: int) -> float | None:
    """The pair's cosine distance on the kind's dup-leg vector
    (:data:`DUP_VECTOR_CHUNK` — ``memory_body`` for memories, the card
    elsewhere), ``None`` when either side lacks an embedded vector."""
    chunk_kind = DUP_VECTOR_CHUNK.get(kind, "card_combined")
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT DISTINCT ON (c.ref_id) c.ref_id, ce.vector "
            "FROM chunks c "
            "JOIN chunk_embeddings ce ON ce.chunk_id = c.chunk_id "
            "  AND ce.status = 'ok' AND ce.vector IS NOT NULL "
            "JOIN embedders em ON em.name = ce.embedder AND em.is_default "
            "WHERE c.ref_id = ANY(%(ids)s) AND c.chunk_kind = %(ck)s "
            "  AND c.retired_at IS NULL "
            "ORDER BY c.ref_id, c.ord",
            {"ids": [a, b], "ck": chunk_kind},
        ).fetchall()
    vecs = {int(r[0]): _coerce_vector(r[1]) for r in rows}
    va, vb = vecs.get(a), vecs.get(b)
    if va is None or vb is None:
        return None
    return _cosine(va, vb)


def _memory_bodies_identical(store: Store, a: int, b: int) -> bool:
    """The body-hash leg for one pair: the two memories' ``memory_body``
    text is byte-identical (same md5 as :func:`_memory_body_twins`)."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT c.ref_id, md5(string_agg(c.text, E'\\n' ORDER BY c.ord)) "
            "FROM chunks c WHERE c.ref_id = ANY(%s) "
            "  AND c.chunk_kind = 'memory_body' AND c.retired_at IS NULL "
            "  AND c.ord >= 0 GROUP BY c.ref_id",
            ([a, b],),
        ).fetchall()
    shas = {int(r[0]): r[1] for r in rows if r[1] is not None}
    return shas.get(a) is not None and shas.get(a) == shas.get(b)


def dup_pair_qualifies(store: Store, a: int, b: int) -> str | None:
    """The dup detector's bars recomputed for one pair at apply time —
    the consumer's deterministic re-check before an approved merge
    writes (review finding: the model's verdict is only as good as the
    state it judged). Returns ``None`` when the pair still qualifies:
    both live, same kind, no taxon dimension clash, and at least one
    leg — embedding distance under :data:`DUP_MAX_DISTANCE` on the
    kind's vector chunk, a shared name/alias term (non-memory), or an
    identical memory body. Else a short phrase for the reject ``why``."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id, kind, title, meta, retired_at FROM refs "
            "WHERE ref_id = ANY(%s)",
            ([a, b],),
        ).fetchall()
    nodes = {int(r[0]): r for r in rows}
    ra, rb = nodes.get(a), nodes.get(b)
    if ra is None or rb is None:
        return "an endpoint no longer exists"
    if ra[4] is not None or rb[4] is not None:
        return "an endpoint is retired"
    kind = str(ra[1])
    if kind != str(rb[1]):
        return "the pair is not same-kind"
    ta, ma = str(ra[2] or ""), ra[3] or {}
    tb, mb = str(rb[2] or ""), rb[3] or {}
    if kind == "taxon" and dimension_clash(ma, mb):
        return "the taxa clash on dimension"
    if kind == "memory" and _memory_bodies_identical(store, a, b):
        return None
    if kind != "memory" and _ref_terms(ma, ta) & _ref_terms(mb, tb):
        return None
    dist = _pair_vector_distance(store, kind, a, b)
    if dist is not None and dist < DUP_MAX_DISTANCE:
        return None
    return (
        "no shared term and no sub-floor embedding distance"
        if dist is None
        else f"the pair now embeds {dist:.3f} apart (floor {DUP_MAX_DISTANCE})"
    )


def duplicate_candidates(
    store: Store,
    *,
    kinds: tuple[str, ...] = GARDEN_KINDS,
    limit: int = 50,
    scan_cap: int = 2000,
    max_distance: float = DUP_MAX_DISTANCE,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
) -> list[GardenCandidate]:
    """Same-kind node pairs that look like one term minted twice.

    Scanned per kind, one window per run: the next
    :func:`dup_window_size` live refs past the kind's saved cursor
    (``cursors['dup_pair:<kind>']``), each compared with every live ref of
    its kind. The cursor to save lands in ``next_cursors`` — successive
    runs walk the kind and wrap at its end (gr504843: the oldest 2,000
    refs, all memories, were the only ones ever read).

    Legs, any suffices (the pair is then judged by the proposer):

    - *embedding*: default-embedder vectors within ``max_distance``
      cosine. taxon/concept compare their ``card_combined`` card; memory
      compares its ``memory_body`` — a memory card is its title cut to
      80 chars, and dream memories share an opening line, so the card
      put distinct memories at distance 0 (gr504843).
    - *body hash* (memory only): byte-identical body text.
    - *lexical* (not memory): a shared normalized name/alias term.

    Hard gate (all legs): a ``taxon`` pair whose metas
    :func:`~precis.taxonomy.nodes.dimension_clash` never qualifies —
    "band gap" in eV and in K are not duplicates however similar the
    embeddings say they are.

    Pair direction convention: ``other_id`` (the lower ref_id, the
    established node) is the proposed *winner*; ``target_id`` is the
    proposed loser the reviews row anchors on.
    """
    cursors = cursors or {}
    pairs: dict[tuple[int, int], dict[str, Any]] = {}
    for kind in kinds:
        ckey = f"dup_pair:{kind}"
        size = dup_window_size(_kind_count(store, kind), scan_cap)
        window, nxt = _scan_window(store, kind, after=cursors.get(ckey, 0), size=size)
        if next_cursors is not None:
            next_cursors[ckey] = nxt
        if not window:
            continue
        for a, b, dist in _dup_embedding_pairs(
            store, kind, window, max_distance=max_distance, limit=limit
        ):
            ev = pairs.setdefault((min(a, b), max(a, b)), {"kind": kind})
            ev["distance"] = round(dist, 4)
            ev["vector"] = DUP_VECTOR_CHUNK.get(kind, "card_combined")
        if kind == "memory":
            for a, b in _memory_body_twins(store, window):
                ev = pairs.setdefault((min(a, b), max(a, b)), {"kind": kind})
                ev["body_identical"] = True
        else:
            for pair, terms in _lexical_pairs(store, kind, window).items():
                ev = pairs.setdefault(pair, {"kind": kind})
                ev["shared_terms"] = terms

    if not pairs:
        return []
    ids = sorted({i for pair in pairs for i in pair})
    with store.pool.connection() as conn:
        nodes: dict[int, tuple[str, dict[str, Any]]] = {
            int(rid): (str(title or ""), meta or {})
            for rid, title, meta in conn.execute(
                "SELECT ref_id, title, meta FROM refs WHERE ref_id = ANY(%s)",
                (ids,),
            ).fetchall()
        }
    parents = _taxon_parents(
        store, [i for pair, ev in pairs.items() if ev["kind"] == "taxon" for i in pair]
    )
    # The proposal pins both endpoints' shas so the consumer can tell at
    # apply time that the pair the judge saw is the pair it would merge.
    shas = _ref_shas(store, ids)
    out: list[GardenCandidate] = []
    for (a, b), ev in pairs.items():
        ta, ma = nodes.get(a, ("", {}))
        tb, mb = nodes.get(b, ("", {}))
        ev.setdefault("titles", [ta, tb])
        if ev["kind"] == "taxon" and dimension_clash(ma, mb):
            continue  # hard gate — never a candidate
        if ev["kind"] != "memory":
            ev.update(_text_evidence(ta, ma, tb, mb))
        if ev["kind"] == "taxon":
            shared = sorted(parents.get(a, set()) & parents.get(b, set()))
            if shared:
                ev["siblings_under"] = shared
        out.append(
            GardenCandidate(
                detector="dup_pair",
                action="merge",
                target_kind="ref",
                target_id=b,  # convention: higher id = proposed loser
                other_id=a,
                title=f"dup pair {ev['kind']} {a}↔{b}",
                evidence=ev,
                payload={
                    "loser": b,
                    "winner": a,
                    "kind": ev["kind"],
                    "shas": {str(i): shas[i] for i in (a, b) if i in shas},
                },
            )
        )
    out.sort(
        key=lambda c: (
            0 if c.evidence.get("body_identical") else 1,
            c.evidence.get("distance", 9.9),
            c.target_id,
        )
    )
    return out[:limit]


# ---------------------------------------------------------------------------
# paper-identity pass — one work ingested as two paper refs
# ---------------------------------------------------------------------------


def _norm_title_sql(col: str) -> str:
    """SQL for the normalized-title key: lowercase, every run of
    non-alphanumerics collapsed to one space, trimmed."""
    return f"btrim(regexp_replace(lower({col}), '[^[:alnum:]]+', ' ', 'g'))"


def _first_surname(authors: Any) -> str:
    """Lowercased first-author surname from a ``refs.authors`` value
    (``[{"family": …}]``, ``["Last, First"]`` or ``["First Last"]``), or
    ``""``."""
    if not isinstance(authors, list) or not authors:
        return ""
    first = authors[0]
    if isinstance(first, dict):
        name = str(first.get("family") or first.get("last") or first.get("name") or "")
    else:
        name = str(first)
    if "," in name:
        name = name.split(",", 1)[0]
    elif name.split():
        name = name.split()[-1]
    return "".join(ch for ch in name.lower() if ch.isalpha())


def _paper_metadata_conflict(
    years: tuple[int | None, int | None],
    authors: tuple[str, str],
    dois: tuple[set[str], set[str]],
) -> str | None:
    """First incompatibility that excludes a title-based paper pair."""
    left_year, right_year = years
    left_author, right_author = authors
    left_dois, right_dois = dois
    if left_dois and right_dois and left_dois.isdisjoint(right_dois):
        return "the papers carry different DOIs"
    if left_year and right_year and abs(left_year - right_year) > 1:
        return "the publication years differ by more than one"
    if left_author and right_author and left_author != right_author:
        return "the first-author surnames differ"
    return None


def paper_identity_candidates(
    store: Store,
    *,
    limit: int = 50,
    min_title_chars: int = PAPER_MIN_TITLE_CHARS,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
) -> list[GardenCandidate]:
    """Live main-text papers sharing a normalized title — the same work
    ingested twice (gr504843: 197 groups / 431 live papers on prod).

    Each extra member of a group pairs with the group's lowest ref_id
    (the established record, proposed *winner*). Evidence names what
    agrees and what is missing: DOI, publication year, first-author
    surname, PDF hash. Hard gates — never a candidate:

    - both papers carry a DOI and the DOIs differ (a preprint and its
      journal version, or an erratum, are distinct records);
    - both carry a year and the years differ by more than one;
    - both carry a first author and the surnames differ.

    Titles shorter than ``min_title_chars`` after normalization
    ("Editorial", "Introduction") are skipped: equal short titles say
    nothing. Supplements, appendices and front/back matter (``pdf_role``)
    are skipped: they share their parent's title by design.

    Groups are walked by lowest ref_id past ``cursors['paper_identity']``;
    the cursor to save lands in ``next_cursors`` (wrapping at the end).
    Proposals only. The consumer applies one only past
    :func:`~precis.graph.garden.paper_gate.paper_identity` (gr512125):
    the first-author comparison here is weaker than a full bibliography match.
    """
    after = (cursors or {}).get("paper_identity", 0)
    norm = _norm_title_sql("r.title")
    with store.pool.connection() as conn:
        groups = conn.execute(
            f"SELECT min(r.ref_id) AS lo, array_agg(r.ref_id ORDER BY r.ref_id) "
            f"FROM refs r "
            f"WHERE r.kind = 'paper' AND r.retired_at IS NULL "
            f"  AND COALESCE(r.pdf_role, 'main') = 'main' "
            f"  AND length({norm}) >= %(min_chars)s "
            f"GROUP BY {norm} HAVING count(*) > 1 AND min(r.ref_id) > %(after)s "
            f"ORDER BY lo LIMIT %(n)s",
            {"min_chars": min_title_chars, "after": after, "n": limit},
        ).fetchall()
        if next_cursors is not None:
            next_cursors["paper_identity"] = (
                int(groups[-1][0]) if len(groups) >= limit else 0
            )
        ids = sorted({int(i) for _lo, members in groups for i in members})
        if not ids:
            return []
        rows = conn.execute(
            "SELECT r.ref_id, r.title, r.year, r.authors, r.pdf_sha256, "
            "  (SELECT array_agg(i.id_value ORDER BY i.id_value) "
            "     FROM ref_identifiers i "
            "    WHERE i.ref_id = r.ref_id AND i.id_kind = 'doi') "
            "FROM refs r WHERE r.ref_id = ANY(%s)",
            (ids,),
        ).fetchall()
    shas = _ref_shas(store, ids)
    info = {
        int(rid): {
            "title": str(title or ""),
            "year": None if year is None else int(year),
            "author": _first_surname(authors),
            "pdf": pdf,
            "dois": sorted({str(d).lower() for d in dois or []}),
        }
        for rid, title, year, authors, pdf, dois in rows
    }
    out: list[GardenCandidate] = []
    for _lo, members in groups:
        winner, *losers = (int(m) for m in members)
        w = info[winner]
        for loser in losers:
            x = info[loser]
            if _paper_metadata_conflict(
                (w["year"], x["year"]),
                (w["author"], x["author"]),
                (set(w["dois"]), set(x["dois"])),
            ):
                continue
            ev: dict[str, Any] = {
                "titles": [w["title"], x["title"]],
                "doi": "same"
                if set(w["dois"]) & set(x["dois"])
                else ("missing" if not (w["dois"] and x["dois"]) else "differs"),
                "dois": [w["dois"], x["dois"]],
                "years": [w["year"], x["year"]],
                "first_authors": [w["author"], x["author"]],
                "same_pdf": bool(w["pdf"]) and w["pdf"] == x["pdf"],
            }
            out.append(
                GardenCandidate(
                    detector="paper_identity",
                    action="merge",
                    target_kind="ref",
                    target_id=loser,
                    other_id=winner,
                    title=f"paper identity {winner}↔{loser}: {w['title'][:80]!r}",
                    evidence=ev,
                    payload={
                        "loser": loser,
                        "winner": winner,
                        "kind": "paper",
                        "shas": {str(i): shas[i] for i in (winner, loser) if i in shas},
                    },
                )
            )
    # Strongest evidence first: a shared DOI or PDF, then the rest.
    out.sort(
        key=lambda c: (
            0 if c.evidence["doi"] == "same" or c.evidence["same_pdf"] else 1,
            c.other_id or 0,
            c.target_id,
        )
    )
    return out[:limit]


# ---------------------------------------------------------------------------
# relink pass — orphan taxa (reach no start node)
# ---------------------------------------------------------------------------


def orphan_taxon_candidates(
    store: Store, *, limit: int = 50, min_distance: float = RELINK_MIN_DISTANCE
) -> list[GardenCandidate]:
    """Live taxon refs reaching no start node (``store.taxon_unrooted``),
    narrowed to the orphans a relink would actually add (the 2026-10-21
    ruling): a candidate survives only when the nearest start node sits
    *past* ``min_distance`` by card cosine — inside it the ``+recall``
    rung already lists that start node, so the proposal restates RAG —
    or when the taxon has no card vector at all.

    Each kept candidate names a *candidate parent* for the
    proposer/judge: the nearest start node by card-embedding distance
    when the orphan has an embedded card, else ``None`` (evidence still
    lists the live starts so the judge has the real choices). A store
    with no start nodes yields nothing — there is nothing to relink
    toward.
    """
    unrooted = store.taxon_unrooted()[:limit]
    if not unrooted:
        return []
    starts = _start_node_ids(store)
    if not starts:
        return []
    orphan_vecs = _card_vectors(store, unrooted)
    start_vecs = _card_vectors(store, starts)

    kept: list[tuple[int, int | None, float | None]] = []
    for rid in unrooted:
        vec = orphan_vecs.get(rid)
        parent: int | None = None
        dist: float | None = None
        if vec is not None and start_vecs:
            q = np.asarray(vec, dtype=float)
            best = min(
                start_vecs.items(),
                key=lambda kv: _cosine(q, np.asarray(kv[1], dtype=float)),
            )
            dist = _cosine(q, np.asarray(best[1], dtype=float))
            if dist <= min_distance:
                continue  # retrieval already surfaces this parent
            parent = best[0]
        kept.append((rid, parent, dist))

    # Pin each endpoint's sha so the relink apply door can tell the pair
    # the judge saw is the pair it would link (gr507641, same convention
    # as the merge detectors).
    shas = _ref_shas(store, [i for rid, parent, _d in kept for i in (rid, parent) if i])
    out: list[GardenCandidate] = []
    for rid, parent, dist in kept:
        ev: dict[str, Any] = {"start_nodes": starts}
        if parent is not None and dist is not None:
            ev["candidate_parent_distance"] = round(dist, 4)
        out.append(
            GardenCandidate(
                detector="orphan",
                action="relink",
                target_kind="ref",
                target_id=rid,
                other_id=parent,
                title=f"taxon {rid} reaches no start node",
                evidence=ev,
                payload={
                    "child": rid,
                    "parent": parent,
                    "relation": "specialises",
                    "shas": {
                        str(i): shas[i]
                        for i in (rid, parent)
                        if i is not None and i in shas
                    },
                },
            )
        )
    return out


# ---------------------------------------------------------------------------
# prune pass — stale nodes, dangling and contradictory edges
# ---------------------------------------------------------------------------


def stale_candidates(
    store: Store,
    *,
    kinds: tuple[str, ...] = GARDEN_KINDS,
    stale_days: int = STALE_DAYS,
    limit: int = 50,
) -> list[GardenCandidate]:
    """Live gardened-kind nodes no edge touches and nobody has viewed or
    touched since ``stale_days`` — retire proposals for the judge.
    Start nodes are exempt (they are anchors, not content)."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT r.ref_id, r.kind, r.title, "
            "  EXTRACT(EPOCH FROM (now() - r.updated_at)) / 86400 AS age_days, "
            "  r.last_viewed_at IS NULL AS never_viewed "
            "FROM refs r "
            "WHERE r.retired_at IS NULL AND r.kind = ANY(%(kinds)s) "
            "  AND r.updated_at < now() - make_interval(days => %(days)s) "
            "  AND (r.last_viewed_at IS NULL "
            "       OR r.last_viewed_at < now() - make_interval(days => %(days)s)) "
            "  AND COALESCE(r.meta->>'start', 'false') <> 'true' "
            "  AND NOT EXISTS (SELECT 1 FROM links l "
            "                  WHERE l.src_ref_id = r.ref_id "
            "                     OR l.dst_ref_id = r.ref_id) "
            "ORDER BY r.ref_id LIMIT %(n)s",
            {"kinds": list(kinds), "days": stale_days, "n": limit},
        ).fetchall()
    return [
        GardenCandidate(
            detector="stale",
            action="prune",
            target_kind="ref",
            target_id=int(rid),
            title=f"stale {kind} {rid}: {title!r}",
            evidence={
                "kind": kind,
                "age_days": round(float(age_days), 1),
                "never_viewed": bool(never_viewed),
                "degree": 0,
            },
            payload={"retire": True},
        )
        for rid, kind, title, age_days, never_viewed in rows
    ]


def dangling_edge_candidates(store: Store, *, limit: int = 50) -> list[GardenCandidate]:
    """Link rows where exactly one endpoint is retired — a live node
    pointing at a dead one. (A *missing* endpoint is impossible under the
    FK; retired is the real case — ``retire_ref`` does not cascade links.)

    Not candidates (gr504843 — 20/20 of the first prod tick were these):

    - both endpoints retired: live reads never see the edge, and deleting
      it only loses unretire history;
    - a :data:`PROVENANCE_RELATIONS` edge: it records where something came
      from, which stays true after the source retires;
    - a retired endpoint of a :data:`HISTORY_KINDS` kind: a done todo or
      a retired agentlog is the record of how the live node was made.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT l.link_id, l.src_ref_id, l.dst_ref_id, l.relation, "
            "  (src.retired_at IS NOT NULL) AS src_retired, "
            "  (dst.retired_at IS NOT NULL) AS dst_retired "
            "FROM links l "
            "JOIN refs src ON src.ref_id = l.src_ref_id "
            "JOIN refs dst ON dst.ref_id = l.dst_ref_id "
            "WHERE (src.retired_at IS NULL) <> (dst.retired_at IS NULL) "
            "  AND l.relation <> ALL(%(prov)s) "
            "  AND NOT (src.retired_at IS NOT NULL AND src.kind = ANY(%(hist)s)) "
            "  AND NOT (dst.retired_at IS NOT NULL AND dst.kind = ANY(%(hist)s)) "
            "ORDER BY l.link_id LIMIT %(n)s",
            {
                "n": limit,
                "prov": sorted(PROVENANCE_RELATIONS),
                "hist": sorted(HISTORY_KINDS),
            },
        ).fetchall()
    return [
        GardenCandidate(
            detector="dangling_edge",
            action="prune",
            target_kind="link",
            target_id=int(link_id),
            other_id=int(dst),
            title=f"edge {link_id} {rel}: {src}→{dst} touches a retired ref",
            evidence={
                "src": int(src),
                "dst": int(dst),
                "relation": rel,
                "src_retired": bool(src_ret),
                "dst_retired": bool(dst_ret),
            },
            payload={"delete_link": int(link_id)},
        )
        for link_id, src, dst, rel, src_ret, dst_ret in rows
    ]


def cycle_edge_candidates(store: Store, *, limit: int = 50) -> list[GardenCandidate]:
    """2-cycles in the taxon specialises/generalises DAG (A→B ∧ B→A).
    The write path guards cycle inserts; a cycle in the data is corrupted
    state — propose pruning the younger of the two edges."""
    from precis.store._taxon_ops import _EDGES

    with store.pool.connection() as conn:
        pairs = conn.execute(
            f"""
            WITH RECURSIVE {_EDGES}
            SELECT e1.child, e1.parent FROM e e1
             WHERE EXISTS (
               SELECT 1 FROM e e2
                WHERE e2.child = e1.parent AND e2.parent = e1.child)
               AND e1.child < e1.parent
             ORDER BY e1.child, e1.parent
             LIMIT %(n)s
            """,
            {"n": limit},
        ).fetchall()
    out: list[GardenCandidate] = []
    for child, parent in pairs:
        with store.pool.connection() as conn:
            links = conn.execute(
                "SELECT link_id FROM links "
                "WHERE ((src_ref_id = %(a)s AND dst_ref_id = %(b)s) "
                "   OR (src_ref_id = %(b)s AND dst_ref_id = %(a)s)) "
                "  AND relation IN ('specialises', 'generalises') "
                "ORDER BY link_id",
                {"a": int(child), "b": int(parent)},
            ).fetchall()
        if len(links) < 2:
            continue
        younger = max(int(l[0]) for l in links)
        out.append(
            GardenCandidate(
                detector="cycle_edge",
                action="prune",
                target_kind="link",
                target_id=younger,
                other_id=int(parent),
                title=f"taxon 2-cycle {child}↔{parent}: prune link {younger}",
                evidence={
                    "nodes": [int(child), int(parent)],
                    "cycle_links": [int(l[0]) for l in links],
                },
                payload={"delete_link": younger},
            )
        )
    return out


def redundant_link_candidates(
    store: Store,
    *,
    scan_cap: int = 2000,
    limit: int = 50,
    top_k: int = PRUNE_TOP_K,
    max_distance: float = PRUNE_MAX_DISTANCE,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
    probe_budget_s: float = PRUNE_PROBE_BUDGET_S,
) -> list[GardenCandidate]:
    """Machine ``related-to`` edges that only restate the index.

    A link qualifies when ``relation='related-to'`` and
    ``links.trust_origin`` is ``generated`` or ``computed`` (human- and
    legacy-authored edges are never candidates), both endpoints carry a
    default-embedder ``card_combined`` vector, the pair are *mutual*
    top-``top_k`` neighbours in the card index, and their cosine
    distance is at or below ``max_distance``. Inside the recall
    floor the fisheye already lists the endpoints for each other, so the
    stored edge adds nothing — it only makes the render noisier.

    Scans the next ``scan_cap`` machine ``related-to`` rows by
    ``link_id`` past the saved cursor (``cursors['redundant_link']``;
    the cursor to save lands in ``next_cursors`` and wraps at the end,
    so successive runs cover every link) and emits at most ``limit``
    candidates. Proposal rows only — apply stays merge-only, so a
    ``prune`` proposal is never carried out by code; it queues for a
    human.
    """
    after = (cursors or {}).get("redundant_link", 0)
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT link_id, src_ref_id, dst_ref_id FROM links "
            "WHERE relation = 'related-to' "
            "  AND trust_origin IN ('generated', 'computed') "
            "  AND link_id > %(after)s "
            "ORDER BY link_id LIMIT %(cap)s",
            {"cap": scan_cap, "after": after},
        ).fetchall()
    if next_cursors is not None:
        next_cursors["redundant_link"] = (
            int(rows[-1][0]) if len(rows) >= scan_cap else 0
        )
    if not rows:
        return []
    vecs = _card_vectors(
        store, sorted({int(r[1]) for r in rows} | {int(r[2]) for r in rows})
    )
    # The distance bound is the cheap leg — filter per link first so the
    # ANN neighbour lookups run only for endpoints that could still
    # qualify.
    near: list[tuple[int, int, int, float]] = []
    for link_id, a, b in rows:
        va, vb = vecs.get(int(a)), vecs.get(int(b))
        if va is None or vb is None:
            continue
        dist = _cosine(va, vb)
        if dist <= max_distance:
            near.append((int(link_id), int(a), int(b), dist))
    if not near:
        return []
    # Closest pairs first, probed in batches: stop once ``limit``
    # candidates are found or the probe budget is spent, and return what
    # was found rather than being abandoned at the detector deadline.
    near.sort(key=lambda t: (t[3], t[0]))
    started = time.monotonic()
    neighbours: dict[int, frozenset[int]] = {}
    out: list[GardenCandidate] = []
    for i, (link_id, a, b, d) in enumerate(near):
        if len(out) >= limit:
            break
        if a not in neighbours or b not in neighbours:
            if time.monotonic() - started > probe_budget_s:
                log.info(
                    "garden: redundant_link probe budget spent after %d of %d pairs",
                    i,
                    len(near),
                )
                break
            batch = {
                e
                for _, x, y, _ in near[i : i + PRUNE_PROBE_BATCH]
                for e in (x, y)
                if e not in neighbours
            }
            neighbours.update(_top_k_card_neighbours(store, batch, vecs, k=top_k))
        if b not in neighbours.get(a, ()) or a not in neighbours.get(b, ()):
            continue
        out.append(
            GardenCandidate(
                detector="redundant_link",
                action="prune",
                target_kind="link",
                target_id=link_id,
                title=(
                    f"machine related-to {link_id} {a}↔{b} duplicates the "
                    f"index (mutual top-{top_k}, dist {d:.3f})"
                ),
                evidence={
                    "a": a,
                    "b": b,
                    "distance": round(d, 4),
                    "mutual_top_k": top_k,
                },
                payload={
                    "link_id": link_id,
                    "a": a,
                    "b": b,
                    "distance": round(d, 4),
                },
            )
        )
    out.sort(key=lambda c: (float(c.payload["distance"]), c.target_id))
    return out[:limit]


# ---------------------------------------------------------------------------
# tag-sweep pass — under-tagged refs on an in-use namespace
# ---------------------------------------------------------------------------


def untagged_candidates(
    store: Store,
    *,
    namespaces: tuple[str, ...] = ("DOMAIN", "TOPIC"),
    kinds: tuple[str, ...] = ("finding", "paper", "concept", "memory"),
    min_seeded: int = TAG_SWEEP_MIN_SEEDED,
    scan_cap: int = 2000,
    limit: int = 50,
    cursors: dict[str, int] | None = None,
    next_cursors: dict[str, int] | None = None,
) -> list[GardenCandidate]:
    """Live refs of ``kinds`` carrying no tag in ``namespaces`` while at
    least ``min_seeded`` same-kind live refs do — the namespace is in use
    for the kind and this ref was skipped. The proposed *value* is the
    proposer's job; the candidate only carries the gap.

    Bounded like the other wide scans: per kind, the next ``scan_cap``
    live refs past the saved cursor (``cursors['untagged:<kind>']``) are
    inspected; the cursor to save lands in ``next_cursors`` and wraps at
    the kind's end, so successive runs walk the whole kind (gr504843).
    The per-kind seeded counts are computed ONCE in the ``seeded`` CTE —
    the original shape ran one ``ref_tags``×``tags``×``refs`` count per
    scanned row, an O(refs × ref_tags) nest that hit the statement
    timeout on the first prod run before any candidate was emitted
    (gr503580)."""
    cursors = cursors or {}
    windows: list[int] = []
    for kind in kinds:
        ckey = f"untagged:{kind}"
        window, nxt = _scan_window(
            store, kind, after=cursors.get(ckey, 0), size=scan_cap
        )
        if next_cursors is not None:
            next_cursors[ckey] = nxt
        windows += window
    if not windows:
        return []
    out: list[GardenCandidate] = []
    for ns in namespaces:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "WITH seeded AS ("
                "  SELECT r2.kind, count(*) AS n FROM ref_tags rt "
                "   JOIN tags t ON t.tag_id = rt.tag_id "
                "   JOIN refs r2 ON r2.ref_id = rt.ref_id "
                "  WHERE t.namespace = %(ns)s AND r2.retired_at IS NULL "
                "    AND r2.kind = ANY(%(kinds)s) GROUP BY r2.kind) "
                "SELECT s.ref_id, s.kind, s.title FROM refs s "
                "JOIN seeded d ON d.kind = s.kind AND d.n >= %(min_seed)s "
                "WHERE s.ref_id = ANY(%(win)s) AND NOT EXISTS ("
                "  SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
                "   WHERE rt.ref_id = s.ref_id AND t.namespace = %(ns)s) "
                "ORDER BY s.ref_id LIMIT %(n)s",
                {
                    "kinds": list(kinds),
                    "ns": ns,
                    "min_seed": min_seeded,
                    "win": windows,
                    "n": limit,
                },
            ).fetchall()
        for rid, kind, title in rows:
            out.append(
                GardenCandidate(
                    detector="untagged",
                    action="tag",
                    target_kind="ref",
                    target_id=int(rid),
                    title=f"{kind} {rid} has no {ns}: tag ({title!r})",
                    evidence={"namespace": ns, "kind": kind},
                    payload={"namespace": ns},
                )
            )
    return out[:limit]


# ---------------------------------------------------------------------------
# split pass — polysemy signals
# ---------------------------------------------------------------------------


def polysemy_candidates(
    store: Store,
    *,
    kinds: tuple[str, ...] = ("taxon", "concept"),
    limit: int = 50,
) -> list[GardenCandidate]:
    """Two signal classes, different strengths:

    - *evidence*: a live ``finding`` linked to the node carrying
      ``meta.annotation='polysemy'`` (or ``meta.polysemy='true'``) — the
      split trigger the spec names. ``meta.uses`` (a string list) names
      the incompatible senses when the annotator captured them.
    - *hint*: a taxon reachable upward to ≥2 distinct start nodes — a
      term sitting in two root hierarchies is often two senses
      conflated. Marked ``hint=True``; weaker than a finding and the
      proposer prompt says so.
    """
    out: list[GardenCandidate] = []
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT f.ref_id, f.title, f.meta, n.ref_id, n.title "
            "FROM refs f "
            "JOIN links l ON l.src_ref_id = f.ref_id OR l.dst_ref_id = f.ref_id "
            "JOIN refs n ON n.ref_id = (CASE WHEN l.src_ref_id = f.ref_id "
            "     THEN l.dst_ref_id ELSE l.src_ref_id END) "
            "WHERE f.kind = 'finding' AND f.retired_at IS NULL "
            "  AND (f.meta->>'annotation' = 'polysemy' "
            "       OR f.meta->>'polysemy' = 'true') "
            "  AND n.retired_at IS NULL AND n.kind = ANY(%(kinds)s) "
            "ORDER BY n.ref_id, f.ref_id LIMIT %(n)s",
            {"kinds": list(kinds), "n": limit},
        ).fetchall()
    for fid, ftitle, fmeta, nid, ntitle in rows:
        uses = (fmeta or {}).get("uses") or []
        out.append(
            GardenCandidate(
                detector="polysemy",
                action="split",
                target_kind="ref",
                target_id=int(nid),
                other_id=int(fid),
                title=f"polysemy finding fi{fid} on {ntitle!r}",
                evidence={
                    "finding_id": int(fid),
                    "finding_title": ftitle,
                    "uses": list(uses),
                    "hint": False,
                },
                payload={"uses": list(uses)},
            )
        )

    # disjoint-cluster hint: taxa with >=2 folded parents reachable to
    # >=2 distinct start nodes.
    from precis.store._taxon_ops import _EDGES

    with store.pool.connection() as conn:
        multi = conn.execute(
            f"""
            WITH RECURSIVE {_EDGES}
            SELECT e.child, array_agg(DISTINCT e.parent) AS parents
              FROM e GROUP BY e.child
             HAVING count(DISTINCT e.parent) >= 2
             ORDER BY e.child LIMIT %(n)s
            """,
            {"n": limit},
        ).fetchall()
    for child, parents in multi:
        starts = sorted(set(store.taxon_start_nodes_reached(int(child))))
        if len(starts) < 2:
            continue
        out.append(
            GardenCandidate(
                detector="polysemy",
                action="split",
                target_kind="ref",
                target_id=int(child),
                title=f"taxon {child} sits under {len(starts)} start nodes",
                evidence={
                    "hint": True,
                    "parents": [int(p) for p in parents],
                    "start_nodes": starts,
                },
                payload={"starts": starts},
            )
        )
    return out[:limit]


# ---------------------------------------------------------------------------
# siblings pass — exclusive-axis label confusion
# ---------------------------------------------------------------------------


def sibling_confusion_candidates(
    store: Store,
    *,
    exclusive_axes: tuple[str, ...] = (),
    limit: int = 50,
) -> list[GardenCandidate]:
    """Sibling taxa on a *declared-exclusive* axis a classifier can't
    separate: same parent, same ``meta.axis``, and either

    - a shared classified instance (one live ref ``instance-of``/``has-instance``
      both siblings), or
    - a per-run label swap: an instance's edge into sibling A carries
      ``links.meta.run=r1`` and into sibling B ``meta.run=r2``, ``r1≠r2``.

    The exclusivity declaration is a caller input
    (``params.exclusive_axes`` on the job) until the taxonomy lands axis
    declarations — nothing in the graph marks an axis exclusive today.
    Similarity alone is NOT a signal here (the 2026-10-05 sibling-
    disjointness ruling): disjoint siblings with similar labels yield
    nothing without a concrete confusion trace.
    """
    if not exclusive_axes:
        return []
    from precis.store._taxon_ops import _EDGES

    with store.pool.connection() as conn:
        pairs = conn.execute(
            f"""
            WITH RECURSIVE {_EDGES}
            SELECT e1.parent, e1.axis, e1.child AS a, e2.child AS b
              FROM e e1 JOIN e e2
                ON e2.parent = e1.parent AND e2.axis IS NOT DISTINCT FROM e1.axis
               AND e2.child > e1.child
             WHERE e1.axis = ANY(%(axes)s)
             ORDER BY e1.parent, e1.child, e2.child
             LIMIT %(n)s
            """,
            {"axes": list(exclusive_axes), "n": limit},
        ).fetchall()
    inst_links = (
        "SELECT l.src_ref_id AS inst, l.dst_ref_id AS tx, l.meta->>'run' AS run "
        "  FROM links l WHERE l.relation = 'instance-of' "
        " UNION ALL "
        "SELECT l.dst_ref_id, l.src_ref_id, l.meta->>'run' "
        "  FROM links l WHERE l.relation = 'has-instance'"
    )
    out: list[GardenCandidate] = []
    for parent, axis, a, b in pairs:
        with store.pool.connection() as conn:
            shared = [
                int(r[0])
                for r in conn.execute(
                    f"SELECT x.inst FROM ({inst_links}) x "
                    "WHERE x.tx = ANY(%(t)s) "
                    "GROUP BY x.inst HAVING count(DISTINCT x.tx) = 2 "
                    "ORDER BY x.inst",
                    {"t": [int(a), int(b)]},
                ).fetchall()
            ]
            swaps = conn.execute(
                f"SELECT DISTINCT a.inst, a.run, b.run FROM ({inst_links}) a "
                f"JOIN ({inst_links}) b ON b.inst = a.inst AND b.tx = %(b)s "
                "WHERE a.tx = %(a)s AND b.tx = %(b)s "
                "  AND a.run IS NOT NULL AND b.run IS NOT NULL "
                "  AND a.run <> b.run "
                "ORDER BY a.inst LIMIT %(n)s",
                {"a": int(a), "b": int(b), "n": limit},
            ).fetchall()
        if not shared and not swaps:
            continue
        out.append(
            GardenCandidate(
                detector="sibling_confusion",
                action="merge",  # judge may instead propose sharpen/re-axis
                target_kind="ref",
                target_id=int(b),
                other_id=int(a),
                title=f"sibling confusion on axis {axis!r}: {a} vs {b}",
                evidence={
                    "axis": axis,
                    "parent": int(parent),
                    "shared_instances": shared,
                    "run_swaps": [
                        {"instance": int(i), "run_a": ra, "run_b": rb}
                        for i, ra, rb in swaps
                    ],
                },
                payload={
                    "axis": axis,
                    "siblings": [int(a), int(b)],
                    "options": ["merge", "sharpen", "re-axis", "re-parent"],
                },
            )
        )
    return out


# ---------------------------------------------------------------------------
# dispatch table
# ---------------------------------------------------------------------------


def detectors_for(passes: tuple[str, ...]) -> list[str]:
    """Expand ``params.pass`` values into detector names."""
    out: list[str] = []
    if "all" in passes:
        for p, detectors in _DETECTOR_BY_PASS.items():
            if p not in OPT_IN_PASSES:
                out.extend(detectors)
    for p in passes:
        out.extend(_DETECTOR_BY_PASS.get(p, ()))
    return sorted(set(out))


@dataclass(slots=True)
class DetectorRun:
    """One :func:`run_detectors` pass: the concatenated candidates plus
    ``skipped`` — the names of detectors that hit their statement timeout
    or wall-clock budget and were skipped so the rest could still run —
    ``cursors``, the scan positions to save for the next run (only from
    detectors that finished) — and ``skipped_considered``, candidates
    dropped because their target was considered-and-unchanged inside the
    review window."""

    candidates: list[GardenCandidate] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    #: Unavailable evidence sources, separate from verified findings.
    not_checked: dict[str, str] = field(default_factory=dict)
    cursors: dict[str, int] = field(default_factory=dict)
    skipped_considered: int = 0


def run_detectors(
    store: Store,
    *,
    passes: tuple[str, ...] = ("all",),
    kinds: tuple[str, ...] = GARDEN_KINDS,
    limit: int = 50,
    scan_cap: int = 2000,
    stale_days: int = STALE_DAYS,
    tag_namespaces: tuple[str, ...] = ("DOMAIN", "TOPIC"),
    tag_kinds: tuple[str, ...] = ("finding", "paper", "concept", "memory"),
    exclusive_axes: tuple[str, ...] = (),
    detector_deadline_s: float = DETECTOR_DEADLINE_S,
    cursors: dict[str, int] | None = None,
    considered_days: int = CONSIDERED_DAYS,
) -> DetectorRun:
    """Run the detectors selected by ``passes`` and concatenate their
    candidates (each detector already bounded by ``limit``).

    ``cursors`` are the scan positions the last run saved
    (``dup_pair:<kind>``, ``untagged:<kind>``, ``redundant_link``); the
    windowed detectors start past them and report where the next run
    should start in ``DetectorRun.cursors``. A skipped detector reports
    nothing, so its window is retried.

    Each detector runs under ``detector_deadline_s`` wall-clock via
    :func:`call_with_deadline` (``<= 0`` disables) — an over-budget
    detector is abandoned on its daemon thread and its queries still die
    at the role's ``statement_timeout``. A detector cancelled by Postgres
    (``QueryCanceled``) or abandoned past its own budget is logged with
    its name and elapsed seconds, lands in ``skipped``, and the pass
    continues with the remaining detectors — one slow detector must not
    zero the tick (gr503580).
    """
    from precis.content import stood_down

    if message := stood_down("memory", "garden detectors"):
        import logging

        logging.getLogger(__name__).info(message)
        return DetectorRun()

    out = DetectorRun()
    saved = dict(cursors or {})
    for det in detectors_for(passes):
        fn: Callable[[], list[GardenCandidate]] | None = None
        # Each detector writes its own dict: an abandoned (timed-out)
        # detector's late writes land in a dict nobody reads.
        nxt: dict[str, int] = {}
        unchecked: dict[str, str] = {}
        if det == "dup_pair":
            fn = partial(
                duplicate_candidates,
                store,
                kinds=kinds,
                limit=limit,
                scan_cap=scan_cap,
                cursors=saved,
                next_cursors=nxt,
            )
        elif det == "orphan":
            fn = partial(orphan_taxon_candidates, store, limit=limit)
        elif det == "stale":
            fn = partial(
                stale_candidates, store, kinds=kinds, stale_days=stale_days, limit=limit
            )
        elif det == "dangling_edge":
            fn = partial(dangling_edge_candidates, store, limit=limit)
        elif det == "cycle_edge":
            fn = partial(cycle_edge_candidates, store, limit=limit)
        elif det == "redundant_link":
            fn = partial(
                redundant_link_candidates,
                store,
                scan_cap=scan_cap,
                limit=limit,
                cursors=saved,
                next_cursors=nxt,
            )
        elif det == "untagged":
            fn = partial(
                untagged_candidates,
                store,
                namespaces=tag_namespaces,
                kinds=tag_kinds,
                scan_cap=scan_cap,
                limit=limit,
                cursors=saved,
                next_cursors=nxt,
            )
        elif det == "paper_identity":
            fn = partial(
                paper_identity_candidates,
                store,
                limit=limit,
                cursors=saved,
                next_cursors=nxt,
            )
        elif det in {
            "anchor_rot",
            "compact",
            "dangling_mention",
            "entity_claim_stale",
            "griped",
            "host_facts",
            "negative_undated",
            "notation",
            "review_due",
            "source_drift",
            "thread_shape",
            "title_shape",
        }:
            fn = partial(
                {
                    "anchor_rot": anchor_rot_candidates,
                    "compact": compact_candidates,
                    "dangling_mention": dangling_mention_candidates,
                    "entity_claim_stale": entity_claim_stale_candidates,
                    "griped": griped_candidates,
                    "host_facts": host_facts_candidates,
                    "negative_undated": negative_undated_candidates,
                    "notation": notation_candidates,
                    "review_due": review_due_candidates,
                    "source_drift": source_drift_candidates,
                    "thread_shape": thread_shape_candidates,
                    "title_shape": title_shape_candidates,
                }[det],
                store,
                scan_cap=scan_cap,
                limit=limit,
                cursors=saved,
                next_cursors=nxt,
            )
        elif det in {"restated_claim", "grab_bag"}:
            fn = partial(
                {
                    "restated_claim": restated_claim_candidates,
                    "grab_bag": grab_bag_candidates,
                }[det],
                store,
                scan_cap=scan_cap,
                limit=limit,
                cursors=saved,
                next_cursors=nxt,
                not_checked=unchecked,
            )
        elif det == "grounding_audit":
            from precis.graph.garden.grounding import grounding_audit_candidates

            fn = partial(
                grounding_audit_candidates,
                store,
                scan_cap=scan_cap,
                limit=limit,
                cursors=saved,
                next_cursors=nxt,
            )
        elif det == "polysemy":
            fn = partial(polysemy_candidates, store, limit=limit)
        elif det == "sibling_confusion":
            fn = partial(
                sibling_confusion_candidates,
                store,
                exclusive_axes=exclusive_axes,
                limit=limit,
            )
        if fn is None:
            continue
        started = time.monotonic()
        try:
            found = (
                call_with_deadline(
                    fn, deadline_s=detector_deadline_s, label=f"garden:{det}"
                )
                if detector_deadline_s > 0
                else fn()
            )
        except (QueryCanceled, DeadlineExceeded) as exc:
            log.warning(
                "garden: detector %s skipped after %.1fs — %s",
                det,
                time.monotonic() - started,
                exc,
            )
            out.skipped.append(det)
            continue
        out.candidates += found
        out.cursors.update(nxt)
        out.not_checked.update(unchecked)
    if considered_days > 0 and out.candidates:
        fresh = freshly_considered(
            store,
            [c.target_id for c in out.candidates if c.target_kind == "ref"],
            [c.target_id for c in out.candidates if c.target_kind == "link"],
            days=considered_days,
        )
        # review_due already checks the SHA, checklist version, explicit
        # expiry and type-specific age. The legacy 30-day skip knows neither
        # version nor expiry and would hide valid review debt. A griped
        # candidate is a reader's open complaint (gr657257): a review that
        # predates or missed it must not silence it.
        kept = [
            c
            for c in out.candidates
            if c.detector in ("review_due", "griped", "grounding_audit")
            or (c.target_kind, c.target_id) not in fresh
        ]
        out.skipped_considered = len(out.candidates) - len(kept)
        # A compact candidate dropped as freshly-considered already had
        # its restated pages read — park the page cursors so the re-emit
        # sees the same evidence once the considered window lapses
        # (gr800411, review td800465). The window cursor moves on: the
        # skip is a deliberate evaluation, not a starved budget.
        for cand in out.candidates:
            if cand not in kept and cand.detector == "compact":
                for suffix in ("t", "r", "tr"):
                    ckey = f"compact:restated:{cand.target_id}:{suffix}"
                    if ckey in saved:
                        out.cursors[ckey] = saved[ckey]
                    else:
                        out.cursors.pop(ckey, None)
        out.candidates = kept
    return out


__all__ = [
    "CONSIDERED_DAYS",
    "DETECTOR_DEADLINE_S",
    "DUP_MAX_DISTANCE",
    "DUP_MIN_LEXICAL",
    "DUP_VECTOR_CHUNK",
    "GARDEN_KINDS",
    "HISTORY_KINDS",
    "MEMORY_REVIEW_MATCH_CAP",
    "PAPER_MIN_TITLE_CHARS",
    "PASS_CHOICES",
    "PROVENANCE_RELATIONS",
    "PRUNE_MAX_DISTANCE",
    "PRUNE_TOP_K",
    "RELINK_MIN_DISTANCE",
    "SHORT_SIBLING_MAX_WORDS",
    "SIBLING_REJECT_REASON",
    "STALE_DAYS",
    "DetectorRun",
    "GardenCandidate",
    "anchor_rot_candidates",
    "compact_candidates",
    "cycle_edge_candidates",
    "dangling_edge_candidates",
    "dangling_mention_candidates",
    "detectors_for",
    "dup_pair_qualifies",
    "dup_window_size",
    "duplicate_candidates",
    "entity_claim_stale_candidates",
    "fix_markers",
    "freshly_considered",
    "grab_bag_candidates",
    "griped_candidates",
    "host_facts_candidates",
    "memory_expiry_shape",
    "negative_undated_candidates",
    "notation_candidates",
    "orphan_taxon_candidates",
    "paper_identity_candidates",
    "polysemy_candidates",
    "redundant_link_candidates",
    "restated_claim_candidates",
    "review_due_candidates",
    "route_replay",
    "run_detectors",
    "short_sibling_pair",
    "sibling_confusion_candidates",
    "source_drift_candidates",
    "stale_candidates",
    "thread_shape_candidates",
    "title_shape_candidates",
    "untagged_candidates",
]
