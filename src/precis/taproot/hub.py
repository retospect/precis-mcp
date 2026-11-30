"""Taproot Phase 2 — the single write door for claim hubs + evidence edges.

Build ticket: `me694691`; governance:
taproot evidence relations; design: `me694691` §"The core
model".

**Single write path.** Every hub-finding and every
``establishes``/``corroborates``/``contradicts`` edge is written through
this module — a raw ``INSERT``/``store.add_link`` for these relations
elsewhere bypasses the ``TAPROOT:claim`` guards and is a defect.

Six write functions, each documented on its own: :func:`mint_hub`,
:func:`attach_evidence`, :func:`apply_placement`, :func:`link_claims`,
:func:`apply_extraction`, :func:`merge_hubs`. Plus the reground-era removal
door — :func:`remove_evidence` / :func:`reattach_as_disputes`, logged via
:func:`append_reground_log` and guarded by :class:`WouldStrandHub`.

Callers: ``workers/chase.py::_taproot_bridge`` (forward bridge),
``workers/hub_refine.py``, :mod:`precis.taproot.authoring` /
:mod:`precis.taproot.backfill`.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from psycopg.errors import UniqueViolation

from precis.errors import BadInput
from precis.identity import (
    make_pub_id,
    make_taproot_hub_paper_id,
    normalize_text_for_hash,
)
from precis.ingest.provenance import check_ref_retraction
from precis.store._draft_ops import content_sha
from precis.store._links_ops import claim_link_door
from precis.store._refs_ops import CITE_HANDLE, CITE_LIST_SEP, fi_cite_pattern
from precis.store.revision_context import trust_door
from precis.store.types import ONE_PAGE_COVERAGE_NOTE, ActorSlug, ChunkInsert, Tag
from precis.taproot.canon import (
    NONEMPIRICAL_ARTIFACT_TYPES,
    NOT_HYPOTHESIS_PREDICATE_PARAMS,
    STATUS_CANONICAL,
    STATUS_NAMESPACE,
    TAPROOT_CLAIM,
    TAPROOT_NAMESPACE,
    CanonicalClaim,
    NotClaim,
    Placement,
    claim_sha,
    not_hypothesis_predicate_sql,
)
from precis.taproot.claim_type import (
    META_CLAIM_TYPE,
    META_CLAIM_TYPE_BY,
    claim_type_of,
    find_hub_by_sentence,
    policy_for,
    register_sentence_id,
)
from precis.taproot.notation import lint_notation
from precis.utils.coerce import num_finite
from precis.utils.link_tag_ops import validate_relation

if TYPE_CHECKING:
    from precis.store.store import Store

log = logging.getLogger(__name__)

#: The three evidence-edge roles a ``paper --> hub`` link may carry
#: (taproot.md Axis A). ``establishes`` = originator (migration 0094);
#: ``corroborates`` (0085) and ``contradicts`` (0001) reuse existing slugs —
#: endpoint kinds disambiguate. Each is still validated through
#: :func:`validate_relation` against the live ``relations`` table before write.
HUB_ROLES: frozenset[str] = frozenset({"establishes", "corroborates", "contradicts"})

#: Claim→claim advisory link relations a hub may carry to ANOTHER hub
#: (migration 0100, taproot evidence relations amendment; migration 0126,
#: taproot-atomic-claims; migration 0151, disputes/contradicts split).
#: ``refines`` = "source hub is a sharper/reworded version of the target
#: hub"; ``conjunct-of`` = "source hub is one atomic conjunct of the target
#: composite hub" (docs/backlog/taproot-atomic-claims.md); ``disputes`` =
#: "source hub appears to conflict with the target hub — non-blocking open
#: question, free to file" (docs/backlog/disputes-edge-nonblocking-disagreement.md
#: D3/D4); ``explains`` = "source hub is the mechanism/cause that explains
#: the target hub" (migration 0203, the "X because Y" causal split — explaining
#: atom -> explained atom, acyclic, never feeds ``derive_evidence``/trust/the
#: cite fallback); ``contradicts`` is adjudication-derived (Part 2) and NOT
#: fileable through this door. All link-don't-merge, NO evidence flow (each hub keeps
#: its own paper→hub edges). Written through :func:`link_claims` (the single
#: write door), distinct from the paper→hub evidence edges of
#: :data:`HUB_ROLES`.
CLAIM_LINK_RELATIONS: frozenset[str] = frozenset(
    {"refines", "conjunct-of", "disputes", "explains"}
)

#: The causal-split relation (migration 0203): explaining hub -> explained
#: hub. Named so :func:`link_claims`' cycle guard and
#: :func:`apply_extraction`'s pair minting share one spelling.
EXPLAINS_RELATION = "explains"

#: The default role :func:`apply_placement` attaches with. ``corroborates`` is
#: the *safe* assumption — never falsely claim a paper is the originator.
#: Promotion to ``establishes`` is a derivation over the citation graph
#: (taproot.md §"Seniority is derived", Phase 2c/3), not a write-time guess.
_DEFAULT_ROLE = "corroborates"

#: :func:`attach_evidence`'s src-kind guard (open #15: only paper-sourced
#: claims get evidence) — defense-in-depth behind
#: :func:`precis.taproot.authoring.resolve_paper_ref_id`'s authoritative
#: check, for any caller that reaches this door directly. The single
#: definition (:mod:`precis.taproot.seniority`'s read side and
#: :mod:`precis.taproot.authoring`'s ``_SUPPORTER_KINDS`` both import this
#: rather than each keeping their own copy — the three-way hand-duplication
#: this replaced was exactly the "KindSpec facts re-hardcoded downstream"
#: drift class).
#:
#: **Deliberately NOT derived from ``KindSpec.corpus_role``.** Every kind
#: flagged ``corpus_role="evidence"`` is ``{paper, patent, datasheet,
#: edgar}`` — a pure derivation would silently widen what counts as
#: scientific-claim evidence, which is a scope call on what "evidence"
#: means for a Taproot claim hub (taproot.md open #15: "only paper-sourced
#: claims become hubs"; the patent addition itself came from a deliberate
#: design doc, patent-evidence-parity; ``edgar`` was
#: approved as an evidence source by a matching human call, as was
#: ``datasheet`` — a manufacturer datasheet is a primary technical document
#: the same way a patent is), not a mechanical fact this codebase already
#: declared elsewhere. The set currently *equals* the ``corpus_role``
#: derivation, but a future evidence-flagged kind still joins here only by
#: human call — widening stays a decision, and
#: ``tests/test_kind_totality.py`` pins the two sets against each other so
#: divergence in either direction is a visible failure, not drift. See also
#: :mod:`precis.taproot.seniority`'s read-query docstring, which needs the
#: same set to stay in lock-step with whatever this evolves to.
EVIDENCE_SRC_KINDS: frozenset[str] = frozenset(
    {"paper", "patent", "edgar", "datasheet"}
)

#: A second, SEPARATE evidence-source set for a ``pathway`` src
#: — deliberately never folded into :data:`EVIDENCE_SRC_KINDS`. That set is
#: pinned by ``tests/test_kind_totality.py`` against the corpus_role
#: derivation and re-exported to :mod:`precis.taproot.seniority`'s
#: citation-graph originator derivation, which walks ``cites`` edges among
#: supporters — meaningless for a compute artifact that cites nothing. A
#: pathway is content-addressed, not provenance-addressed: it earns
#: citability from its OWN trust summary (:func:`_pathway_evidence_meta`),
#: not from a citation graph, and it attaches at an explicitly weaker tier
#: (``meta.tier == "computed"``) than a paper/patent measurement — never as
#: an ``establishes`` originator. Guarded separately in
#: :func:`attach_evidence`, below.
PATHWAY_EVIDENCE_KINDS: frozenset[str] = frozenset({"pathway"})


class TitleRoundTripError(RuntimeError):
    """Raised when a just-written ``refs.title`` doesn't read back
    byte-for-byte equal to the sentence the write door intended to persist
    (failure mode: ``docs/backlog/hub-title-200-truncation-via-stale-mcp.md``).

    Raised by :func:`_assert_title_round_trip` inside the write's own
    transaction/savepoint at both real write doors (:func:`mint_hub`,
    :func:`refine_claim_sentence`) — a failed mint always beats a silently
    truncated one.
    """


def _assert_title_round_trip(conn: Any, ref_id: int, intended: str, *, op: str) -> None:
    """Read ``refs.title`` for ``ref_id`` back on ``conn`` and assert it
    equals ``intended`` exactly, raising :class:`TitleRoundTripError`
    otherwise. Must be called inside the same transaction/savepoint as the
    title write, before it commits — see the class docstring."""
    row = conn.execute("SELECT title FROM refs WHERE ref_id = %s", (ref_id,)).fetchone()
    persisted = str(row[0]) if row is not None and row[0] is not None else None
    if persisted != intended:
        raise TitleRoundTripError(
            f"{op}: ref_id={ref_id} title round-trip mismatch after write -- "
            f"intended {len(intended)} chars, persisted {len(persisted or '')} "
            f"chars. Likely cause: a caller running stale code that still "
            "truncates refs.title (see "
            "docs/backlog/hub-title-200-truncation-via-stale-mcp.md)."
        )


def _grounding_chunk_ord(
    store: Store, *, paper_ref_id: int, meta: dict[str, Any] | None
) -> int | None:
    """Resolve an evidence edge's grounding chunk to its ``ord``, or ``None``.

    ``meta.source_handle`` names the specific paper chunk that supports the
    claim — a ``pc<chunk_id>`` universal handle, or the chase's per-hop
    ``slug~ord`` form. Returning the chunk's ``ord`` lets
    :func:`attach_evidence` materialise ``src_chunk_id`` so the edge renders
    ``pc<id>`` and two passages of one paper become two edges, instead of
    one collapsed ref-level (``pa<id>``) edge.

    Best-effort and defensive: a missing/unresolvable handle, one resolving
    to a *different* paper than this edge's source, or an ``ord`` with no
    live body chunk (``ord >= 0``, not retired) all yield ``None`` — the
    edge stays ref-level rather than grounding at the wrong paper or handing
    ``add_link`` a nonexistent ``(ref, ord)``.
    """
    if not meta:
        return None
    handle = meta.get("source_handle")
    if not handle or not isinstance(handle, str):
        return None

    # Resolve the handle to a *candidate* ord, by form:
    candidate: int | None = None

    # Form 1: pc<chunk_id> universal handle → resolve to (ref, ord).
    try:
        resolved = store.resolve_handle(handle)
    except Exception:  # defensive — a malformed handle never fails the write
        resolved = None
    if resolved is not None and resolved.chunk_id is not None:
        if resolved.chunk_ord is None:
            return None
        if resolved.ref_id != paper_ref_id:
            log.warning(
                "taproot: source_handle %r resolves to ref_id=%s, not the "
                "edge's paper ref_id=%s — attaching ref-level (no grounding)",
                handle,
                resolved.ref_id,
                paper_ref_id,
            )
            return None
        candidate = resolved.chunk_ord
    else:
        # Form 2: slug~ord (chase's per-hop pointer). The ord is the chunk
        # position within this edge's paper; trust paper_ref_id
        # (authoritative) and take the ord from the tail.
        _, sep, tail = handle.rpartition("~")
        if not sep:
            return None
        try:
            candidate = int(tail)
        except ValueError:
            return None

    # Shared live-body-chunk verification for BOTH forms: ground only at a
    # live (``retired_at IS NULL``) real body chunk (``ord >= 0``) of this
    # paper. Guards the resolve_handle path — which does NOT filter retired
    # rows or card variants — against grounding at a soft-retired passage
    # (re-ingest/dedup) or an ``ord < 0`` card chunk, and keeps a stale
    # ``add_link(src_pos=ord)`` from a since-removed passage from raising.
    if candidate is None or candidate < 0:
        return None
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM chunks WHERE ref_id = %s AND ord = %s AND "
            "retired_at IS NULL AND ord >= 0",
            (paper_ref_id, candidate),
        ).fetchone()
    return candidate if row is not None else None


#: The chunk-classifier axis (``data/axes/patent_example.yaml``) that tags a
#: patent description paragraph ``worked`` / ``prophetic`` / ``none`` — see
#: that file's header for the US tense-of-performance convention.
_PATENT_EXAMPLE_NS = "PATENT_EXAMPLE"
_PATENT_EXAMPLE_PROPHETIC = "prophetic"

#: Fixed, deterministic caveat text appended to an evidence edge whose
#: grounding chunk is a patent paragraph the ``patent_example`` axis tagged
#: ``prophetic`` (patent-evidence-parity phase 4). Mechanical injection only — this never touches the
#: taproot verify LLM prompt; an unclassified chunk (axis hasn't run yet)
#: or a ``worked``/``none`` tag gets no caveat at all.
PROPHETIC_EXAMPLE_CAVEAT = (
    "prophetic example (proposed, not performed) — corroborates at best"
)


def _prophetic_caveat(c: Any, *, ref_id: int, ord_: int | None) -> str | None:
    """:data:`PROPHETIC_EXAMPLE_CAVEAT` iff the grounding chunk
    ``(ref_id, ord_)`` carries ``PATENT_EXAMPLE:prophetic`` — else ``None``.

    Reads ``chunk_tags`` directly (not ``v_chunk_tags_all``): the axis is
    chunk-level, so only the chunk's own tag counts, never an inherited
    ref-level tag. ``ord_ is None`` (a ref-level edge — no grounding chunk
    was resolved) always yields ``None``; there is no "the chunk" to check.
    """
    if ord_ is None:
        return None
    row = c.execute(
        "SELECT 1 FROM chunk_tags ct "
        "JOIN tags t ON t.tag_id = ct.tag_id "
        "JOIN chunks ch ON ch.chunk_id = ct.chunk_id "
        "WHERE ch.ref_id = %s AND ch.ord = %s "
        "AND t.namespace = %s AND t.value = %s",
        (ref_id, ord_, _PATENT_EXAMPLE_NS, _PATENT_EXAMPLE_PROPHETIC),
    ).fetchone()
    return PROPHETIC_EXAMPLE_CAVEAT if row is not None else None


def _is_claim_hub(ref_id: int, *, conn: Any) -> bool:
    """True iff ``ref_id`` is a live ``finding`` carrying ``TAPROOT:claim``."""
    row = conn.execute(
        """
        SELECT 1
        FROM refs r
        JOIN ref_tags rt ON rt.ref_id = r.ref_id
        JOIN tags t ON t.tag_id = rt.tag_id
                   AND t.namespace = %(ns)s AND t.value = %(val)s
        WHERE r.ref_id = %(rid)s AND r.kind = 'finding' AND r.retired_at IS NULL
        LIMIT 1
        """,
        {"ns": TAPROOT_NAMESPACE, "val": TAPROOT_CLAIM, "rid": ref_id},
    ).fetchone()
    return row is not None


def _is_hypothesis_hub(ref_id: int, *, conn: Any) -> bool:
    """True iff ``ref_id`` asserts a conjecture: the inverse of
    :func:`~precis.taproot.canon.not_hypothesis_predicate_sql`, the one
    reader of the ``meta.artifact_type`` marker
    ``handlers/_finding_hypothesis.py`` writes at mint."""
    row = conn.execute(
        f"SELECT NOT {not_hypothesis_predicate_sql()} FROM refs r "
        "WHERE r.ref_id = %(rid)s",
        {"rid": ref_id, **NOT_HYPOTHESIS_PREDICATE_PARAMS},
    ).fetchone()
    return bool(row and row[0])


def _hub_claim_type(ref_id: int, *, conn: Any) -> str | None:
    """The hub's persisted ``refs.meta.claim_type`` (``None`` if unsorted)."""
    row = conn.execute("SELECT meta FROM refs WHERE ref_id = %s", (ref_id,)).fetchone()
    return claim_type_of(row[0] if row is not None else None)


def _is_composite_hub(ref_id: int, *, conn: Any) -> bool:
    """True iff ``ref_id`` carries a live inbound ``conjunct-of`` edge from a
    live ``finding`` — i.e. it is a **composite** claim hub, not an atom or a
    plain undecomposed hub (docs/backlog/taproot-atomic-claims.md).

    Deliberately no ``TAPROOT:claim`` tag join on the source:
    :func:`link_claims` (the only writer of ``conjunct-of``) already guards
    both endpoints are live claim hubs at write time, so a re-check here is
    redundant. :mod:`precis.taproot.seniority` (``conjunct_atoms_bulk``) and
    :mod:`precis.workers.hub_refine` each keep their own literal copy of this
    predicate rather than sharing a connection-agnostic helper — deliberate,
    not an oversight.
    """
    row = conn.execute(
        """
        SELECT 1
          FROM links l
          JOIN refs a ON a.ref_id = l.src_ref_id
         WHERE l.dst_ref_id = %s
           AND l.relation = 'conjunct-of'
           AND a.kind = 'finding'
           AND a.retired_at IS NULL
         LIMIT 1
        """,
        (ref_id,),
    ).fetchone()
    return row is not None


#: The composite hub's not-a-claim audit memo key (step 8,
#: docs/backlog/taproot-atomic-claims.md) — mirrors ``hub_refine``'s
#: ``taproot_rejected`` memo *shape* (deduped by key, never re-litigated)
#: but keyed by ``claim_sha(text)`` of the rejected fragment, **not** a ref
#: id: a rejected conjunct is never minted, so it has no ref id to key by.
#: Don't "fix" this to a ref-id key later — there is no ref for it to be.
_NOT_CLAIMS_META_KEY = "taproot_not_claims"

#: ``meta`` key on a minted composite hub recording whether the extraction
#: LLM wrote the composite sentence (``"model"``) or
#: :func:`precis.taproot.canon._coerce_extraction` synthesized it from the
#: source sentence (``"coerced"``). Absent on atom hubs and pre-marker hubs.
_COMPOSITE_SOURCE_META_KEY = "composite_source"


def _enqueue_conflict_sweep(store: Store, hub_ref_id: int, *, conn: Any) -> None:
    """The mint trigger of the closed claim-conflict-search spec: queue
    the new hub's ``conflict_sweep`` job inside the mint savepoint, so a
    claim is swept for opposition promptly after it exists rather than
    when the backfill walk reaches it. Best-effort and never a reason a
    mint fails: the enqueue runs in its own nested savepoint and any
    failure is logged. Dark unless the ``conflict_search`` service is
    enabled, and skipped when the live sweep backlog is at the mint
    fan-out cap (gr637060) — either way
    :func:`~precis.workers.conflict_search.enqueue_conflict_sweep`
    returns ``None``, writes nothing, and the standing pass sweeps the
    hub later from its watermark. Local import — ``workers.
    conflict_search`` imports :data:`HUB_ROLES` from this module."""
    from precis.workers.conflict_search import enqueue_conflict_sweep

    try:
        with conn.transaction():
            enqueue_conflict_sweep(store, hub_ref_id, reason="mint", conn=conn)
    except Exception:
        log.warning(
            "taproot: conflict_sweep enqueue failed for hub %d (mint unaffected)",
            hub_ref_id,
            exc_info=True,
        )


#: Hop cap for :func:`_merge_survivor` — a longer collapse chain is a
#: cycle or corruption, not merge history.
_MERGE_CHAIN_MAX_HOPS = 8


def _merge_survivor(c: Any, ref_id: int) -> int:
    """The live hub ``ref_id``'s identity now belongs to (gr477211).

    ``ref_id`` itself when it is live. A merged loser
    (:func:`merge_hubs`) is soft-deleted but keeps its ``pub_id`` rows, so
    a re-mint of its exact ``(sentence, scope)`` used to converge onto the
    retired loser. A retired hub whose only remaining link is its
    ``loser --refines--> winner`` collapse record (the merge repoints or
    drops every other edge) resolves to that winner, hop by hop. Anything
    else retired comes back unchanged — this does not guess why a hub was
    deleted.
    """
    current = ref_id
    for _ in range(_MERGE_CHAIN_MAX_HOPS):
        row = c.execute(
            "SELECT retired_at FROM refs WHERE ref_id = %s", (current,)
        ).fetchone()
        if row is None or row[0] is None:
            return current
        links = c.execute(
            "SELECT src_ref_id, dst_ref_id, relation FROM links "
            "WHERE src_ref_id = %s OR dst_ref_id = %s LIMIT 2",
            (current, current),
        ).fetchall()
        if (
            len(links) != 1
            or int(links[0][0]) != current
            or links[0][2] != MERGE_COLLAPSE_RELATION
        ):
            return ref_id
        current = int(links[0][1])
    return ref_id


def _recorded_successor_step(conn: Any, ref_id: int) -> int | None:
    """One recorded successor hop for a **retired** finding, or ``None``
    when nothing names one. Order — cheapest and most common first:

    1. a merge collapse hop — ``merge_hubs`` leaves the retired loser
       exactly one link, its ``loser --refines--> winner`` collapse
       record. One hop only, under :func:`_merge_survivor`'s
       only-remaining-link guard: an intermediate retired finding whose
       own next hop is a supersede stamp or publish record is re-examined
       by the caller's loop on the next step, so a mixed chain
       (collapse, then stamp) still resolves — :func:`_merge_survivor`
       is all-or-nothing and would return the original loser here;
    2. the plain supersede stamp — ``delete(kind='finding',
       superseded_by='fi<M>')`` writes ``meta.superseded_by = 'fi<M>'``
       and migrates the links away, so there is no collapse edge to
       follow;
    3. the hub retirement procedure's publish record
       (``nanopub_publish.retired_successor_ref_id``, gr760607), whose
       links likewise moved to the successor;
    4. an inbound ``supersedes`` tombstone edge (``new supersedes old``).

    Non-``fi`` successors (``md:``/``python:`` stamps) name no ref and
    fall through to the later steps.
    """
    row = conn.execute(
        "SELECT retired_at, meta->>'superseded_by' FROM refs WHERE ref_id = %s",
        (ref_id,),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    links = conn.execute(
        "SELECT src_ref_id, dst_ref_id, relation FROM links "
        "WHERE src_ref_id = %s OR dst_ref_id = %s LIMIT 2",
        (ref_id, ref_id),
    ).fetchall()
    if (
        len(links) == 1
        and int(links[0][0]) == ref_id
        and links[0][2] == MERGE_COLLAPSE_RELATION
    ):
        return int(links[0][1])
    stamped = row[1]
    if stamped:
        m = re.fullmatch(r"fi(\d+)", stamped.strip())
        if m is not None:
            return int(m.group(1))
    rec = conn.execute(
        "SELECT retired_successor_ref_id FROM nanopub_publish "
        "WHERE claim_ref_id = %s AND retired_reason IS NOT NULL "
        "ORDER BY updated_at DESC, id DESC LIMIT 1",
        (ref_id,),
    ).fetchone()
    if rec is not None and rec[0] is not None:
        return int(rec[0])
    edge = conn.execute(
        "SELECT l.src_ref_id FROM links l JOIN refs r ON r.ref_id = l.src_ref_id "
        "WHERE l.dst_ref_id = %s AND l.relation = 'supersedes' "
        "AND r.retired_at IS NULL AND r.kind = 'finding' "
        "ORDER BY l.link_id LIMIT 1",
        (ref_id,),
    ).fetchone()
    return int(edge[0]) if edge is not None else None


def resolve_successor_ref_id(conn: Any, ref_id: int) -> int | None:
    """The **live finding** a retired finding's records point at, or
    ``None`` when no recorded successor exists (gr690419 — the dangling
    ``[fi]`` cite repair repoints to this hub; ``None`` means reground by
    hand). Follows :func:`_recorded_successor_step` hop by hop — one
    recorded hop per step, so a successor that was itself merged or
    superseded resolves to the final live hub even when the chain mixes
    record kinds (a collapse edge into a supersede stamp, say) — capped
    as :func:`_merge_survivor` caps a collapse chain.
    """
    current = ref_id
    for _ in range(_MERGE_CHAIN_MAX_HOPS):
        nxt = _recorded_successor_step(conn, current)
        if nxt is None:
            return None
        row = conn.execute(
            "SELECT retired_at IS NOT NULL, kind FROM refs WHERE ref_id = %s",
            (nxt,),
        ).fetchone()
        if row is None:
            return None
        if not row[0]:
            return int(nxt) if row[1] == "finding" else None
        current = int(nxt)
    return None


def _scope_named(value: str, sentence_key: str) -> bool:
    """Whether the sentence itself names this scope value, as whole words
    (``air`` is not named by "fairly")."""
    v = normalize_text_for_hash(value)
    if len(v) < 3:
        return False
    return re.search(rf"(?<!\w){re.escape(v)}(?!\w)", sentence_key) is not None


def _restates_scope(
    new_scope: dict[str, Any], hub_scope: dict[str, Any], sentence_key: str
) -> bool:
    """Whether two scopes on the same sentence describe one claim.

    Claim sentences are self-contained (``canon.CLAIM_FORM_RULES``), so a
    scope axis the sentence names is pinned by the sentence: a differing
    value on the other side is a leaked label (the citing draft's subject,
    fi449493's ``material=Carbon nanobuds`` on a sentence about "carbon
    nanomaterials"), not a narrower claim. An axis neither side's value is
    named in is real scope — ``material=A`` vs ``material=B`` on a sentence
    naming neither stays two hubs.
    """
    for key in set(new_scope) | set(hub_scope):
        a = str(new_scope.get(key) or "")
        b = str(hub_scope.get(key) or "")
        if normalize_text_for_hash(a) == normalize_text_for_hash(b):
            continue
        if not (_scope_named(a, sentence_key) or _scope_named(b, sentence_key)):
            return False
    return True


def _find_restated_hub(c: Any, claim: CanonicalClaim) -> int | None:
    """A hub already stating ``claim.sentence`` under a scope that
    :func:`_restates_scope` reconciles with ``claim.scope`` — the
    draft-scoped restatement the scope-hashed ``pub_id`` misses (gr477211).

    Sentence first, scope second: candidates are claim hubs whose title
    normalizes to the same sentence, live ones first, then merged losers
    (resolved to their survivor); an exact scope match wins over a
    reconciled one. Driven from the ``TAPROOT:claim`` tag, so the scan is
    over hubs, not every finding.
    """
    sentence_key = normalize_text_for_hash(claim.sentence)
    if not sentence_key:
        return None
    rows = c.execute(
        """
        SELECT r.ref_id, r.title, r.meta->'scope', r.retired_at IS NOT NULL
          FROM tags t
          JOIN ref_tags rt ON rt.tag_id = t.tag_id
          JOIN refs r ON r.ref_id = rt.ref_id
         WHERE t.namespace = %s AND t.value = %s
           AND r.kind = 'finding'
           AND regexp_replace(lower(btrim(r.title)), '\\s+', ' ', 'g') = %s
         ORDER BY r.retired_at IS NOT NULL, r.ref_id
        """,
        (TAPROOT_NAMESPACE, TAPROOT_CLAIM, " ".join(claim.sentence.lower().split())),
    ).fetchall()
    new_scope = dict(claim.scope)
    matches: list[tuple[bool, bool, int]] = []
    for ref_id, title, scope, retired in rows:
        if normalize_text_for_hash(title) != sentence_key:
            continue
        hub_scope = dict(scope or {})
        if not _restates_scope(new_scope, hub_scope, sentence_key):
            continue
        survivor = _merge_survivor(c, int(ref_id))
        if retired and survivor == int(ref_id):
            continue  # deleted for some other reason — not a convergence target
        exact = {k: str(v) for k, v in hub_scope.items()} == {
            k: str(v) for k, v in new_scope.items()
        }
        matches.append((not exact, bool(retired), survivor))
    return min(matches)[2] if matches else None


def mint_hub(
    store: Store,
    claim: CanonicalClaim,
    *,
    set_by: ActorSlug = "agent",
    conn: Any = None,
    extra_meta: dict[str, Any] | None = None,
) -> int:
    """Create a new ``TAPROOT:claim`` ``finding`` hub. Returns its ref_id.

    Only paper-grounded claims become hubs (open #15) — the caller
    (:func:`apply_placement`) supplies that provenance; this primitive just
    writes it. The hub is a ``finding``: ``claim.sentence`` -> ``title`` and
    a ``finding_body`` chunk at ``ord=0`` (the chunk :func:`canon.block`
    ANN-retrieves over for dedup); ``claim.scope`` -> ``meta.scope``; tagged
    ``STATUS:canonical`` + ``TAPROOT:claim``. System-writer path — the
    agent-facing door is ``FindingHandler.put``; taproot dedups upstream via
    canonicalization, so this write is direct. The title write is asserted
    round-trip inside the same savepoint (:class:`TitleRoundTripError`).

    Citability (slice F): also writes a 6-char ``pub_id`` to
    ``ref_identifiers``, deterministic per ``(claim.sentence, claim.scope)``
    via :func:`make_taproot_hub_paper_id`, so draft prose can cite
    ``[<pub_id>]`` like any other ref.

    **Converge-to-attach on a pub_id collision.** A freshly minted hub's
    embedding lands async, so two callers racing on the identical claim
    (e.g. concurrent chase passes) can both resolve ``place() == "new"``
    for the same deterministic pub_id. This looks the pub_id up first
    (attach, no write); a second caller that still races past that check
    catches the ``UniqueViolation`` on insert, rolls back only its own
    savepoint, and resolves to the winner's ref_id — the caller always
    gets back a real hub ref_id, never a dropped edge.

    **Sentence first, scope second** (gr477211). After a pub_id miss the
    lookup tries the landscape sentence identity, then
    :func:`_find_restated_hub`: the same sentence under a scope its own
    words reconcile (a draft's subject leaked into ``scope``) converges
    instead of forking. Every identity hit on a merged loser resolves to
    the live winner (:func:`_merge_survivor`).

    ``extra_meta`` merges additional ``meta`` keys at insert time (used by
    :func:`apply_extraction` to seed a composite hub's not-claims memo);
    applied only on an actual insert — a converge-to-existing branch returns
    the existing hub untouched (:func:`_merge_not_claims_memo` handles the
    non-destructive merge case on the ``attach`` side).

    An actual insert also queues the hub's ``conflict_sweep`` job
    (:func:`_enqueue_conflict_sweep`, dark unless the ``conflict_search``
    service is enabled) — every new claim hunts its own opposition
    shortly after mint, not only when the backfill reaches it.
    """
    if (extra_meta or {}).get("artifact_type") in NONEMPIRICAL_ARTIFACT_TYPES:
        raise BadInput(
            f"artifact_type={(extra_meta or {})['artifact_type']!r} cannot be set at "
            "mint — report/definition are approve-only (the approve payload's "
            "`artifact_type`), never a mint-time shape",
        )
    paper_id = make_taproot_hub_paper_id(claim.sentence, claim.scope)
    pub_id = make_pub_id(paper_id)
    policy = policy_for(claim.claim_type)

    def _existing_hub(c: Any) -> int | None:
        row = c.execute(
            "SELECT ref_id FROM ref_identifiers WHERE id_kind = %s AND id_value = %s",
            ("pub_id", pub_id),
        ).fetchone()
        if row is not None:
            # A merged loser keeps its pub_id: converge onto the winner,
            # never onto the soft-deleted loser.
            return _merge_survivor(c, int(row[0]))
        # Sentence-only identity (claim_type.py): a hub whose type dedups
        # on the sentence alone (landscape) registered its sentence; ANY
        # mint of that sentence — whatever scope the citing draft leaked
        # into it (fi449493 vs fi192855) — converges onto that parent.
        landscape = find_hub_by_sentence(c, claim.sentence)
        if landscape is not None:
            return landscape
        # Any other type: same sentence, scope reconciled by the sentence's
        # own words (gr477211) — the type may be unset or not yet landscape.
        return _find_restated_hub(c, claim)

    def _mint(c: Any) -> int:
        meta: dict[str, Any] = {"scope": dict(claim.scope), "source": "taproot"}
        if claim.claim_type is not None:
            meta[META_CLAIM_TYPE] = claim.claim_type
            meta[META_CLAIM_TYPE_BY] = "llm"
        if extra_meta:
            meta.update(extra_meta)
        intended_title = claim.sentence.strip()
        ref = store.insert_ref(
            kind="finding",
            slug=None,
            title=intended_title,
            meta=meta,
            conn=c,
        )
        _assert_title_round_trip(c, ref.id, intended_title, op="mint_hub")
        store.chunks.insert_chunks(
            ref.id,
            [
                ChunkInsert(
                    ord=0,
                    text=claim.sentence.strip(),
                    meta={"chunk_kind": "finding_body"},
                )
            ],
            conn=c,
        )
        # pub_id — same (id_kind, id_value, ref_id, source) shape
        # FindingHandler.put inserts, so the same resolve-side query
        # (`ref_identifiers WHERE id_kind = 'pub_id'`) finds this hub.
        # No ON CONFLICT: a collision here means a concurrent mint_hub
        # call won the race for this exact claim (see the converge-to-
        # attach note above) — caught by the caller, not swallowed here.
        c.execute(
            "INSERT INTO ref_identifiers (id_kind, id_value, ref_id, source) "
            "VALUES (%s, %s, %s, %s)",
            ("pub_id", pub_id, ref.id, "taproot"),
        )
        if policy.dedup_sentence_only:
            register_sentence_id(c, int(ref.id), claim.sentence)
        # STATUS:canonical — a canonicalized claim node, not an in-flight
        # chase; its state is its derived evidence, not a chase lifecycle
        # (system-set — deliberately NOT STATUS:tracing like a put() finding,
        # which would drag the hub into the chase claim + hide it from the
        # default finding search).
        store.add_tag(
            ref.id,
            Tag.closed(STATUS_NAMESPACE, STATUS_CANONICAL),
            set_by="system",
            replace_prefix=True,
            conn=c,
        )
        store.add_tag(
            ref.id,
            Tag.closed(TAPROOT_NAMESPACE, TAPROOT_CLAIM),
            set_by=set_by,
            replace_prefix=True,
            conn=c,
        )
        _enqueue_conflict_sweep(store, int(ref.id), conn=c)
        # The next mint's dedup gate ANN-searches finding_body: get this
        # one embedded within seconds, not at the next materializer batch.
        from precis.workers.embed import nudge_fresh_embed

        nudge_fresh_embed(store, conn=c, reason=f"mint_hub fi{ref.id}")
        log.info("taproot: minted hub ref_id=%s pub_id=%s", ref.id, pub_id)
        return int(ref.id)

    def _do(c: Any) -> int:
        existing = _existing_hub(c)
        if existing is not None:
            log.info(
                "taproot: hub already exists for pub_id=%s ref_id=%s "
                "(converged to attach, no new hub minted)",
                pub_id,
                existing,
            )
            return existing
        try:
            # Savepoint: isolates the ref/chunk/tags/pub_id write so a
            # losing race (UniqueViolation on the pub_id PK) rolls back
            # only this attempt, never the caller's surrounding
            # transaction (e.g. the chase bridge's per-finding conn=).
            with c.transaction():
                return _mint(c)
        except UniqueViolation:
            resolved = _existing_hub(c)
            if resolved is None:  # pragma: no cover — defensive
                raise
            log.info(
                "taproot: mint_hub collided on pub_id=%s — converged to "
                "existing hub ref_id=%s",
                pub_id,
                resolved,
            )
            return resolved

    if conn is not None:
        return _do(conn)
    with store.tx() as c:
        return _do(c)


class HubFrozenError(ValueError):
    """A content edit refused because the hub has signed nanopub bytes.

    Changing live content would diverge it from the immutable artifact;
    correction requires a successor rather than an in-place edit.
    """


def require_rewordable_chunks(
    conn: Any, hub_ref_id: int, users: list[dict[str, Any]]
) -> None:
    """Refuse if replacing a claim's chunks would orphan their users."""
    # Body replacement deletes old chunk rows and FK-cascades their
    # links. Until retargeting is supported, refuse rather than silently
    # orphan a chunk-level user. Ref-level citations remain supported.
    chunk_links = conn.execute(
        "SELECT 1 FROM links l JOIN chunks ch ON "
        "(l.src_chunk_id = ch.chunk_id OR l.dst_chunk_id = ch.chunk_id) "
        "WHERE ch.ref_id = %s AND (ch.chunk_kind = 'finding_body' OR ch.ord < 0) LIMIT 1",
        (hub_ref_id,),
    ).fetchone()
    if chunk_links or any("chunk-reference" in u["relations"] for u in users):
        raise BadInput(
            f"fi{hub_ref_id} has chunk-level users; an in-place edit would orphan them",
            next="chunk-linked claim edits need reference retargeting support; no changes made",
        )


@trust_door("generated")
def refine_claim_sentence(
    store: Store,
    hub_ref_id: int,
    sentence: str | None,
    *,
    scope: dict[str, Any] | None = None,
    set_by: str = "agent",
    attribution: dict[str, str] | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Reword a ``TAPROOT:claim`` hub's claim sentence in place. Returns a
    summary dict.

    The claim sentence lives in three places (:func:`mint_hub`):
    ``refs.title``, the ``finding_body`` chunk (``ord=0``), and implicitly
    the content-derived ``pub_id``. This is the only door that keeps all
    three in sync — the alternative (delete + re-mint) would orphan every
    evidence edge already attached.

    Writes, one transaction:

    1. ``refs.title = sentence.strip()`` (never truncated, round-trip
       asserted — :class:`TitleRoundTripError`); ``meta.scope`` is replaced
       (not merged) when ``scope`` is given, else kept.
    2. ``finding_body`` (``ord=0``) is replaced via DELETE+INSERT
       (:meth:`~precis.store.Store.replace_body_chunk`), so the
       embed/summary cascade re-runs on the new wording.
    3. Every card variant (``ord < 0``) is deleted and nothing re-emits
       one — no pass in this codebase derives a hub's ``card_combined``;
       deleting prevents a stale card matching the OLD wording anywhere.
    4. ``pub_id`` is recomputed from ``(new sentence, effective scope)``.
       If it changed, the new value is INSERTed as an additional
       ``ref_identifiers`` row and the OLD one **kept** as an alias — a
       draft already citing the old ``[<pub_id>]`` must keep resolving. If
       the new pub_id already belongs to a *different* live ref, raises
       :class:`ValueError` rather than silently merging.

    ``sentence=None`` keeps the title read under the hub lock, so a
    scope-only edit cannot undo a concurrent retitle.
    ``attribution`` carries the title editor's writer annotation, saved
    in the same transaction as a changed title or scope so provenance
    cannot outlive a failed edit. An unchanged title and scope leave
    existing attribution intact.
    ``scope=None`` keeps the hub's existing scope; ``conn`` folds the write
    into a caller's open transaction (default: own ``store.tx()``).

    Returns:
        ``{"hub_ref_id", "old_title", "new_title", "pub_id",
        "pub_id_alias_kept", "notation"}`` — ``pub_id_alias_kept`` is True
        iff a new pub_id row was inserted; ``notation`` is
        :func:`~precis.taproot.notation.lint_notation`'s advisory warnings
        for the new sentence (never blocks, never rewrites).

    Flags every live graph user for re-review in the same transaction and
    returns the affected list in ``needs_review``. An unsigned reviewed row
    returns to candidate in place; unchanged edits do not invalidate reviews.

    Refuses (:class:`HubFrozenError`) a hub with a ``signed``, ``anchored`` or
    ``published`` row, or a live row with a historical signed artifact — its identity is in an
    irreversible artifact; supersede it instead. A bulk caller (a notation
    repair sweep) catches that, skips the hub and reports it.

    Raises:
        ValueError: not a live ``TAPROOT:claim`` hub, empty ``sentence``, or
            the new pub_id belongs to a different ref.
        HubFrozenError: the hub's nanopub has already been signed.
        TitleRoundTripError: the written title didn't read back equal.
    """
    stripped = sentence.strip() if sentence else ""
    if sentence is not None and not stripped:
        raise ValueError("refine_claim_sentence requires a non-empty sentence")

    def _do(c: Any) -> dict[str, Any]:
        if not _is_claim_hub(hub_ref_id, conn=c):
            raise ValueError(f"ref_id={hub_ref_id} is not a TAPROOT:claim hub")
        from precis.taproot import consumer_review

        users = consumer_review.lock_users(c, hub_ref_id)
        consumer_review.require_unsigned(c, hub_ref_id)

        row = c.execute(
            "SELECT title, meta FROM refs WHERE ref_id = %s AND retired_at IS NULL",
            (hub_ref_id,),
        ).fetchone()
        if (
            row is None
        ):  # pragma: no cover — defensive, _is_claim_hub already checked live
            raise ValueError(f"ref_id={hub_ref_id} not found")
        old_title = str(row[0] or "")
        current_meta = dict(row[1] or {})
        effective_scope = (
            dict(scope) if scope is not None else dict(current_meta.get("scope") or {})
        )

        new_title = old_title if sentence is None else stripped
        if new_title == old_title and effective_scope == dict(
            current_meta.get("scope") or {}
        ):
            return {
                "hub_ref_id": hub_ref_id,
                "old_title": old_title,
                "new_title": new_title,
                "pub_id": make_pub_id(
                    make_taproot_hub_paper_id(new_title, effective_scope)
                ),
                "pub_id_alias_kept": False,
                "notation": lint_notation(new_title),
                "needs_review": [],
            }
        require_rewordable_chunks(c, hub_ref_id, users)
        # Invalidate an unsigned approval without creating a version row.
        # Keeping the same transaction prevents a signer from winning a stale
        # reviewed→signed CAS after the edit has committed.
        consumer_review.reopen_unsigned(c, hub_ref_id)
        store.update_ref(
            hub_ref_id,
            title=new_title,
            meta_patch={
                **(attribution or {}),
                **({"scope": effective_scope} if scope is not None else {}),
            }
            or None,
            conn=c,
        )
        _assert_title_round_trip(c, hub_ref_id, new_title, op="refine_claim_sentence")

        # (2) finding_body chunk — DELETE+INSERT at ord=0.
        store.chunks.replace_body_chunk(
            hub_ref_id, new_title, chunk_kind="finding_body", source=set_by, conn=c
        )
        from precis.workers.embed import nudge_fresh_embed

        nudge_fresh_embed(store, conn=c, reason=f"reword fi{hub_ref_id}")

        # (3) card variants — no staleness-detecting pass exists for a hub
        # (see the docstring); DELETE so a stale card never keeps matching
        # the old wording, relying on the async card-forge re-emit.
        c.execute("DELETE FROM chunks WHERE ref_id = %s AND ord < 0", (hub_ref_id,))

        # (4) pub_id — recompute, alias the old one, guard a cross-ref collision.
        new_paper_id = make_taproot_hub_paper_id(new_title, effective_scope)
        new_pub_id = make_pub_id(new_paper_id)
        existing = c.execute(
            "SELECT ref_id FROM ref_identifiers "
            "WHERE id_kind = 'pub_id' AND id_value = %s",
            (new_pub_id,),
        ).fetchone()
        alias_kept = False
        if existing is None:
            c.execute(
                "INSERT INTO ref_identifiers (id_kind, id_value, ref_id, source) "
                "VALUES (%s, %s, %s, %s)",
                ("pub_id", new_pub_id, hub_ref_id, "taproot"),
            )
            alias_kept = True
        elif int(existing[0]) != hub_ref_id:
            raise ValueError(
                f"new pub_id={new_pub_id} for the reworded sentence already "
                f"belongs to ref_id={int(existing[0])} — this looks like a "
                "dedup/merge candidate; refine_claim_sentence never merges "
                "hubs silently"
            )
        # else: unchanged (or reverted-to-a-previous-wording) pub_id already
        # on this hub — no-op.

        # (5) sentence-only identity (claim_type.py): a hub whose type dedups
        # on the sentence alone registers its NEW wording too (the old
        # sentence row stays, as the pub_id alias does). Another live hub
        # already holding the new sentence is a merge candidate, logged
        # by register_sentence_id — never a silent merge here either.
        if policy_for(_hub_claim_type(hub_ref_id, conn=c)).dedup_sentence_only:
            other = register_sentence_id(c, hub_ref_id, new_title)
            if other is not None:
                log.warning(
                    "taproot: refined hub %s now states the sentence hub %s "
                    "already holds — merge candidate",
                    hub_ref_id,
                    other,
                )

        log.info(
            "taproot: refined hub ref_id=%s title=%r -> %r pub_id=%s",
            hub_ref_id,
            old_title,
            new_title,
            new_pub_id,
        )
        return {
            "hub_ref_id": hub_ref_id,
            "old_title": old_title,
            "new_title": new_title,
            "pub_id": new_pub_id,
            "pub_id_alias_kept": alias_kept,
            "notation": lint_notation(new_title),
            "needs_review": consumer_review.invalidate(store, c, hub_ref_id, users),
        }

    if conn is not None:
        return _do(conn)
    with store.tx() as c:
        return _do(c)


def _pathway_trust_summary(meta: dict[str, Any]) -> dict[str, Any]:
    """A pathway ref's ``trust_summary`` dict, wherever it landed.

    :func:`precis_pathway.persist.pathway_meta` stores catpath's
    ``results.json`` verbatim under ``meta['results']`` — the shape every
    pathway persisted today carries, so ``trust_summary`` lives at
    ``meta['results']['trust_summary']`` (see also
    :func:`precis.quest.compute._pathway_quality_v1`, the other reader of
    this exact path). Also checked directly at ``meta['trust_summary']``,
    defensively, in case a future persist shape promotes it to the top
    level. ``{}`` when neither location holds a dict.
    """
    top = meta.get("trust_summary")
    if isinstance(top, dict):
        return top
    results = meta.get("results")
    if isinstance(results, dict):
        nested = results.get("trust_summary")
        if isinstance(nested, dict):
            return nested
    return {}


#: Edge-``meta`` keys a caller uses to state the claim's measured
#: magnitude for the magnitude re-check — the compute analogue of
#: ``reground._validate_quote``: there is no text to quote, so the
#: claim's stated barrier (eV) is re-read against the pathway's own
#: ``meta['graph']['links']`` numbers instead. ``claimed_barrier`` opts
#: the check in (a pathway attach without it is not magnitude-checked —
#: nothing was stated to check); ``claimed_barrier_std`` is the stated
#: uncertainty, with ``2 * barrier_std`` of the pathway's own link
#: standing in when the claim gives none. Both ride onto the stored edge
#: meta so the read side
#: (:func:`precis.taproot.seniority._computed_mismatch`) re-checks the
#: same pair against the pathway's CURRENT graph.
CLAIMED_BARRIER_META_KEY = "claimed_barrier"
CLAIMED_BARRIER_STD_META_KEY = "claimed_barrier_std"


def _pathway_graph_barriers(meta: dict[str, Any]) -> list[tuple[float, float]]:
    """``(barrier, barrier_std)`` per reaction step of a pathway's stored
    graph — ``meta['graph']['links']``, the shape
    :func:`precis_pathway.persist.pathway_meta` writes (``graph_json``
    verbatim). ``kind='supply'`` stoichiometry bridges carry no activation
    barrier and are skipped (same filter as
    :func:`precis.utils.reaction_graph._reaction_edges`), as is any link
    whose barrier didn't survive as a finite number."""
    graph = meta.get("graph")
    links = graph.get("links") if isinstance(graph, dict) else None
    out: list[tuple[float, float]] = []
    for e in links or []:
        if not isinstance(e, dict) or e.get("kind") == "supply":
            continue
        b = num_finite(e.get("barrier"))
        if b is None:
            continue
        out.append((b, num_finite(e.get("barrier_std")) or 0.0))
    return out


def pathway_barrier_mismatch(
    *, claimed: float, claimed_std: float | None, pathway_meta: dict[str, Any]
) -> str | None:
    """Why a claim's stated barrier disagrees with the pathway's own
    results, or ``None`` when it matches — the read/write-shared half of
    the magnitude re-check.

    The stated barrier must land within tolerance of SOME reaction-step
    barrier in the pathway's graph (:func:`_pathway_graph_barriers`): the
    stated uncertainty when the claim gives one, ``2 * barrier_std`` of
    that step when it doesn't. The note names the claimed number and the
    nearest computed one (so a refusal reads as evidence, not a bare
    no). A pathway with no computable barrier at all mismatches outright —
    a claim that states a number the pathway never produced has nothing
    to stand on.
    """
    barriers = _pathway_graph_barriers(pathway_meta)
    if not barriers:
        return (
            "the pathway reports no reaction-step barrier in "
            "results.graph.links to check against"
        )
    for b, std in barriers:
        tol = claimed_std if claimed_std is not None else 2 * std
        if abs(claimed - b) <= tol:
            return None
    nearest_b, nearest_std = min(barriers, key=lambda bs: abs(claimed - bs[0]))
    tol = claimed_std if claimed_std is not None else 2 * nearest_std
    return (
        f"claimed barrier {claimed:g} eV vs the pathway's computed "
        f"{nearest_b:g}±{nearest_std:g} eV (nearest of {len(barriers)} "
        f"step(s), tolerance {tol:g} eV)"
    )


def _pathway_evidence_meta(
    *,
    pathway_ref_id: int,
    src_meta: dict[str, Any],
    edge_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate a ``pathway`` src is citable evidence for a claim hub and
    return the edge ``meta`` to merge in.

    Policy: a computed pathway becomes citable evidence once its own
    trust summary says the barrier is available, at an explicitly weaker
    tier than a measurement. Raises :class:`BadInput` naming the
    missing/false field otherwise:

    * ``meta.status == "superseded"`` — a re-dispatch (content-key change)
      already produced a fresher pathway; names ``meta.superseded_by``.
    * ``trust_summary.barrier.available`` not truthy (see
      :func:`_pathway_trust_summary`).
    * no (string) ``meta.content_key`` — the citation pins
      ``(pathway_ref_id, content_key)``, so a pathway that predates
      content-key stamping has nothing to pin.
    * a stated-barrier mismatch — when ``edge_meta`` carries
      :data:`CLAIMED_BARRIER_META_KEY`, the claim's stated barrier is
      re-checked against the pathway's own ``graph.links`` barriers
      (:func:`pathway_barrier_mismatch`, the ``_validate_quote``
      analogue); a mismatch beyond the stated uncertainty names both
      numbers.

    Returns ``{"tier": "computed", "content_key": ..., "pathway_ref_id":
    ...}`` to merge into the evidence edge's ``meta``.
    """
    if src_meta.get("status") == "superseded":
        superseded_by = src_meta.get("superseded_by")
        raise BadInput(
            f"pathway ref_id={pathway_ref_id} is superseded"
            + (f" by ref_id={superseded_by}" if superseded_by is not None else ""),
            next=(
                "attach the superseding pathway instead — a superseded "
                "pathway's content key is stale evidence"
            ),
        )

    trust_summary = _pathway_trust_summary(src_meta)
    barrier = trust_summary.get("barrier")
    barrier = barrier if isinstance(barrier, dict) else {}
    if not barrier.get("available"):
        raise BadInput(
            f"pathway ref_id={pathway_ref_id} trust_summary.barrier.available "
            f"is {barrier.get('available')!r}, not truthy",
            next=(
                "a pathway is citable evidence only once its own trust "
                "summary reports the barrier available — rerun or wait for "
                "the compute to converge"
            ),
        )

    content_key = src_meta.get("content_key")
    if not content_key or not isinstance(content_key, str):
        raise BadInput(
            f"pathway ref_id={pathway_ref_id} carries no meta.content_key",
            next=(
                "this pathway predates content-key stamping — re-dispatch it "
                "so the evidence edge can pin (pathway_ref_id, content_key)"
            ),
        )

    # Magnitude re-check (the _validate_quote analogue): a caller that
    # states the claim's barrier has it re-read against the pathway's own
    # computed numbers rather than accepted on the LLM's word.
    claimed = (edge_meta or {}).get(CLAIMED_BARRIER_META_KEY)
    if claimed is not None:
        claimed_num = num_finite(claimed)
        if claimed_num is None:
            raise BadInput(
                f"meta.{CLAIMED_BARRIER_META_KEY} must be a finite number "
                f"(eV), got {claimed!r}",
                next="pass the claim's stated barrier in eV, or omit the key",
            )
        claimed_std_raw = (edge_meta or {}).get(CLAIMED_BARRIER_STD_META_KEY)
        claimed_std = num_finite(claimed_std_raw)
        if claimed_std_raw is not None and claimed_std is None:
            raise BadInput(
                f"meta.{CLAIMED_BARRIER_STD_META_KEY} must be a finite "
                f"number (eV) or absent, got {claimed_std_raw!r}",
                next="pass the stated uncertainty in eV, or omit the key",
            )
        mismatch = pathway_barrier_mismatch(
            claimed=claimed_num,
            claimed_std=claimed_std,
            pathway_meta=src_meta,
        )
        if mismatch is not None:
            raise BadInput(
                f"pathway ref_id={pathway_ref_id}: {mismatch}",
                next=(
                    "correct the claim's stated barrier, or attach the "
                    "pathway that actually computed it"
                ),
            )

    return {
        "tier": "computed",
        "content_key": content_key,
        "pathway_ref_id": pathway_ref_id,
    }


def run_retraction_checks(
    store: Store, paper_ref_ids: list[int], *, hub_ref_id: int | None = None
) -> None:
    """Drain deferred trigger-1 checks. **Call only outside a transaction.**

    The companion to :func:`attach_evidence`'s ``pending_checks`` sink:
    workers that hand us their own ``conn`` collect the ref ids during the
    write and drain them here once committed. Failures are logged and
    swallowed — the evidence edges are already durable, and an
    opportunistic integrity check must never be able to undo them.
    """
    for paper_ref_id in paper_ref_ids:
        try:
            check_ref_retraction(store, paper_ref_id)
        except Exception:
            log.warning(
                "taproot: retraction check failed for paper_ref_id=%s "
                "(evidence edge%s already written)",
                paper_ref_id,
                f" to hub_ref_id={hub_ref_id}" if hub_ref_id is not None else "",
                exc_info=True,
            )


def attach_evidence(
    store: Store,
    *,
    hub_ref_id: int,
    paper_ref_id: int,
    role: str,
    meta: dict[str, Any] | None = None,
    set_by: str = "agent",
    conn: Any = None,
    check_retraction: bool = True,
    pending_checks: list[int] | None = None,
) -> None:
    """Write one ``paper --role--> hub`` evidence edge.

    ``role`` must be one of :data:`HUB_ROLES` and a registered relation
    (:func:`validate_relation`). ``hub_ref_id`` must be a ``TAPROOT:claim``
    finding, NOT a **composite** hub (raises otherwise); the source must be
    an evidence-source ref (:data:`EVIDENCE_SRC_KINDS`) OR a computed
    ``pathway`` (:data:`PATHWAY_EVIDENCE_KINDS` — see
    :func:`_pathway_evidence_meta` for that branch's own guards and edge
    meta). Directed **paper -> hub**; the hub reads evidence via
    ``links_for(direction='in', relation=role)``. ``meta`` carries the chase
    verdict (``support``/``support_reason``/``caveats``/``char_offset``/
    ``source_handle``). Also the single mechanical choke point for the
    prophetic-example caveat: a patent source whose grounding chunk
    carries ``PATENT_EXAMPLE:prophetic`` gets
    :data:`PROPHETIC_EXAMPLE_CAVEAT` appended to ``meta.caveats`` here,
    never via the verify LLM prompt.

    **Trigger 1 of the demand-driven retraction model** (trigger 2:
    ``precis.export.retraction``'s draft watch button): a ``paper`` source
    gets checked via :func:`precis.ingest.provenance.check_ref_retraction`,
    TTL-gated (30 days); a failure is swallowed and logged, never rolls
    back the edge.

    **Never runs inside an open transaction** (a Crossref round-trip risks
    pool-exhaustion deadlock under a held pgbouncer transaction):
    ``conn=None`` checks after the write's own ``store.tx()`` commits;
    ``conn=<caller's>`` requires ``pending_checks=[]``, drained via
    :func:`run_retraction_checks` after the caller commits.
    ``check_retraction=False`` opts out for bulk/backfill callers and
    network-free tests.
    """
    if role not in HUB_ROLES:
        raise BadInput(
            f"invalid evidence role: {role!r}",
            options=sorted(HUB_ROLES),
            next=f"role must be one of {sorted(HUB_ROLES)}",
        )
    # FK/vocab pre-flight (raises BadInput on an unregistered slug).
    validated = validate_relation(role, store=store)

    # Box for the source ref's kind, set inside ``_do`` and read after the
    # transaction closes — see the retraction-check call below, which must
    # run outside the write-door transaction.
    src_kind_box: dict[str, str] = {}

    def _do(c: Any) -> None:
        if not _is_claim_hub(hub_ref_id, conn=c):
            raise BadInput(
                f"hub_ref_id={hub_ref_id} is not a TAPROOT:claim finding",
                next=(
                    "evidence edges attach only to claim hubs — tag the "
                    "finding TAPROOT:claim (axis:taproot) or pick a claim hub"
                ),
            )
        # Hard backstop (docs/backlog/taproot-atomic-claims.md step 3) behind
        # apply_placement's softer needs_review downgrade — same
        # defense-in-depth as the EVIDENCE_SRC_KINDS check below sitting
        # behind authoring.resolve_paper_ref_id's authoritative check.
        # apply_extraction's own ordering (atoms attach before the
        # conjunct-of link is ever written) never trips this.
        if _is_composite_hub(hub_ref_id, conn=c):
            raise BadInput(
                "evidence attaches to atom hubs; this hub is a composite — "
                "attach to its conjunct atoms",
                next=(
                    "resolve the composite's conjunct atom hubs "
                    "(taproot.seniority.derive_conjuncts) and attach evidence "
                    "to the specific atom this source supports"
                ),
            )
        src = store.fetch_refs_by_ids([paper_ref_id], include_deleted=True).get(
            paper_ref_id
        )
        if src is None:
            raise BadInput(
                f"paper_ref_id={paper_ref_id} does not exist",
                next=(
                    "evidence edges attach only from a paper/patent/pathway source ref"
                ),
            )
        src_kind_box["kind"] = src.kind

        if src.kind in PATHWAY_EVIDENCE_KINDS:
            # Compute evidence — a wholly separate branch from
            # the paper/patent path below: no text chunk to ground at, no
            # DOI to check retraction against (the check_retraction gate
            # below already excludes any non-"paper" kind), and the caveat
            # this attaches is its own trust-summary guard rather than the
            # prophetic-example one.
            if role != "corroborates":
                raise BadInput(
                    f"pathway evidence attaches only as role='corroborates', "
                    f"not {role!r}",
                    next=(
                        "a computed pathway is never a claim's citation-graph "
                        "originator — attach it with role='corroborates'"
                    ),
                )
            pathway_extra = _pathway_evidence_meta(
                pathway_ref_id=paper_ref_id,
                src_meta=dict(src.meta or {}),
                edge_meta=meta,
            )
            pathway_edge_meta = dict(meta or {})
            pathway_edge_meta.update(pathway_extra)
            store.add_link(
                src_ref_id=paper_ref_id,
                dst_ref_id=hub_ref_id,
                relation=validated,
                meta=pathway_edge_meta,
                set_by=set_by,
                conn=c,
            )
            return

        if src.kind not in EVIDENCE_SRC_KINDS:
            raise BadInput(
                f"paper_ref_id={paper_ref_id} is a {src.kind!r} ref, not a "
                "paper/patent",
                next="evidence edges attach only from a paper/patent source ref",
            )
        # Ground the edge at the specific supporting passage when the
        # verdict/spec named one (meta.source_handle → src_chunk_id), so the
        # edge is pc<id>-granular. Falls back to a ref-level (pa<id>) edge
        # when no chunk was named or it can't be resolved to this paper.
        src_pos = _grounding_chunk_ord(store, paper_ref_id=paper_ref_id, meta=meta)
        # Deterministic prophetic-example caveat (patent-evidence-parity
        # phase 4): a patent source whose grounding chunk the
        # ``patent_example`` axis tagged ``prophetic`` gets the fixed
        # caveat appended here, mechanically — never via the verify LLM.
        # This is the single choke point every evidence-edge write
        # (``workers/chase.py``'s forward bridge AND intermediate-hop
        # attach, ``workers/hub_refine.py``'s discovery attach) funnels
        # through, so it's checked once, here, rather than at each caller.
        edge_meta = meta
        if src.kind == "patent":
            caveat = _prophetic_caveat(c, ref_id=paper_ref_id, ord_=src_pos)
            if caveat is not None:
                edge_meta = dict(meta or {})
                caveats = list(edge_meta.get("caveats") or [])
                if caveat not in caveats:
                    caveats.append(caveat)
                edge_meta["caveats"] = caveats
        # One-page PDF source (gr372863): the edge says it rests on a
        # preview, as a ``coverage`` key plus a caveat the existing evidence
        # renderers already show. Corroborated with the physical page count
        # and body volume (gr514187) — the numbered span alone misfires.
        if store.is_one_page_preview(src):
            edge_meta = dict(edge_meta or {})
            edge_meta["coverage"] = "one_page"
            caveats = list(edge_meta.get("caveats") or [])
            if ONE_PAGE_COVERAGE_NOTE not in caveats:
                caveats.append(ONE_PAGE_COVERAGE_NOTE)
            edge_meta["caveats"] = caveats
        link = store.add_link(
            src_ref_id=paper_ref_id,
            src_pos=src_pos,
            dst_ref_id=hub_ref_id,
            relation=validated,
            meta=edge_meta,
            set_by=set_by,
            conn=c,
        )
        if link.src_chunk_id is not None:
            passage = c.execute(
                "SELECT chunk_id, text FROM chunks WHERE ref_id = %s AND chunk_id = %s "
                "AND retired_at IS NULL",
                (paper_ref_id, link.src_chunk_id),
            ).fetchone()
            if (
                passage
                and passage[1]
                and not c.execute(
                    "SELECT 1 FROM evidence_anchors WHERE link_id = %s", (link.id,)
                ).fetchone()
            ):
                chunk_id, text = passage
                quote = (link.meta or {}).get("quote")
                start, end = 0, len(text)
                if isinstance(quote, str) and quote:
                    found = text.find(quote)
                    if found >= 0 and text.find(quote, found + 1) < 0:
                        start, end = found, found + len(quote)
                anchor = store.mint_text_anchor(
                    paper_ref_id, chunk_id, char_start=start, char_end=end, conn=c
                )
                c.execute(
                    "INSERT INTO evidence_anchors (link_id, anchor_id) VALUES (%s, %s)",
                    (link.id, anchor.anchor_id),
                )

    if conn is not None:
        _do(conn)
    else:
        with store.tx() as c:
            _do(c)

    # Trigger 1. Patents have no DOI to check Crossref against, so only
    # a paper source qualifies.
    if not (check_retraction and src_kind_box.get("kind") == "paper"):
        return

    if conn is None:
        # We owned the transaction and it has committed. Safe to check here.
        run_retraction_checks(store, [paper_ref_id], hub_ref_id=hub_ref_id)
    elif pending_checks is not None:
        # The CALLER owns the transaction and it is still open — doing HTTP
        # here would hold a pgbouncer'd server connection across a network
        # round-trip, and check_ref_retraction opens its own connections on
        # top of that (a pool-exhaustion deadlock under load). Hand the ref
        # back instead; the caller drains after its commit.
        pending_checks.append(paper_ref_id)


# ── reground: the edge-REMOVAL door ─────────────────────────────────
#
# ``attach_evidence`` above is the single *write* door; until reground
# (gr693791) there was no *removal* door at all,
# because ``hub_refine`` was strictly additive. Reground audits existing
# edges and auto-removes proxy grounding, so removal needs the same
# single-choke-point treatment — plus one thing attach doesn't need: an
# audit trail. ``links`` has **no ``retired_at`` column**, so a removal is
# a HARD DELETE; nothing is left behind to read afterwards. The log below
# IS the record.


#: ``finding.meta`` key carrying a claim hub's reground audit trail
#: (gr693791 stage 2): an append-only list of
#: :func:`reground_log_entry` records — one per removal, disputes
#: re-attach, or deliberately *withheld* action. Read by the claim page /
#: any human asking "why is this edge gone?".
META_REGROUND_LOG = "reground_log"

#: ``finding.meta`` keys of the two judge memos ``workers/hub_refine`` keeps
#: (one verdict per passage per ``claim_sha``): the reground judge's
#: ``reground_seen`` and the widen arm's per-source ``taproot_rejected``.
#: Defined here so the read side (:func:`reground_counts`, the evidence /
#: fisheye views) never imports a worker.
META_REGROUND_SEEN = "reground_seen"
META_REJECTED = "taproot_rejected"


def human_rejected(meta: dict[str, Any] | None) -> bool:
    """True when ``meta['taproot_rejected']`` marks the CLAIM as rejected by
    a person, not when it holds the widen/reground judges' per-source memo.

    The key is shared: ``workers/hub_refine`` writes ``{source_ref_id:
    {"at", "supports", "contradicts"[, "via"]}}`` — "this paper does not
    support the claim", one entry per judged source — while the mint gate
    and the reword cohort read the key as "a human rejected this claim".
    Read naively, every refined hub looks human-rejected (prod 10-04: 1,124
    live findings carry the memo, 119 of them candidates that approve then
    refused). A judge memo is a dict whose every value is a dict carrying
    ``supports``; anything else truthy (a legacy flag or note) still counts.
    """
    value = (meta or {}).get(META_REJECTED)
    if not value:
        return False
    if isinstance(value, dict) and all(
        isinstance(v, dict) and "supports" in v for v in value.values()
    ):
        return False
    return True


def reground_counts(meta: dict[str, Any] | None) -> tuple[int, int, int]:
    """``(judged, withheld, removed)`` for one claim hub, from its ``meta``.

    ``judged`` = distinct judge memos (``reground_seen`` passages plus
    ``taproot_rejected`` sources not already covered by a seen passage —
    the reground judge writes both for one rejected candidate);
    ``withheld`` = log entries whose action starts ``withheld``;
    ``removed`` = log entries whose action starts ``disputes removed`` (a
    disputing edge taken off the hub; a routine evidence prune, action
    ``removed``, is deliberately not counted). Pure and cheap: the summary
    line on ``view='evidence'`` and the fisheye posture header both read it.
    """
    m = meta or {}
    seen = m.get(META_REGROUND_SEEN) or {}
    rejected = m.get(META_REJECTED) or {}
    seen_refs = {str(k).split(":", 1)[0] for k in seen}
    judged = len(seen) + sum(1 for k in rejected if str(k) not in seen_refs)
    actions = [
        str(e.get("action") or "")
        for e in (m.get(META_REGROUND_LOG) or [])
        if isinstance(e, dict)
    ]
    withheld = sum(1 for a in actions if a.startswith("withheld"))
    removed = sum(1 for a in actions if a.startswith("disputes removed"))
    return judged, withheld, removed


#: Ceiling on :data:`META_REGROUND_LOG` length — oldest entries drop
#: first. Reground is converging-by-construction (the ``reground_seen``
#: sha-memo in :mod:`precis.workers.hub_refine`), so a hub only ever
#: approaches this bound if its claim sentence is re-edited dozens of
#: times; leaving the list unbounded would let one pathological hub grow
#: its ``meta`` row without limit.
REGROUND_LOG_MAX = 200


@dataclass(frozen=True)
class EvidenceHandle:
    """One committed evidence edge at the grain reground diffs on:
    ``(source ref, grounding chunk, relation)``.

    Deliberately **not** the ``links.link_id`` surrogate: the applier's
    read-back (gr693791 §"Applier must enforce
    add-first") has to compare an *intent* it formed before the write
    against state it re-read after the commit, and an intent has no
    link_id. ``src_chunk_id`` is ``None`` for a ref-level (``pa<id>``)
    edge — the same NULL the ``links`` UNIQUE index treats as a distinct
    endpoint.
    """

    src_ref_id: int
    src_chunk_id: int | None
    relation: str


def live_evidence_handles(conn: Any, hub_ref_id: int) -> set[EvidenceHandle]:
    """Every evidence edge (:data:`HUB_ROLES`) currently pointing at
    ``hub_ref_id``, as :class:`EvidenceHandle`\\ s.

    No ``retired_at IS NULL`` filter — ``links`` has no such column, and
    adding one to the predicate *errors* rather than merely
    under-returning (gr693791 §"applier
    contract"). Every row here is live by construction.
    """
    rows = conn.execute(
        "SELECT src_ref_id, src_chunk_id, relation FROM links "
        "WHERE dst_ref_id = %s AND relation = ANY(%s)",
        (hub_ref_id, sorted(HUB_ROLES)),
    ).fetchall()
    return {
        EvidenceHandle(
            src_ref_id=int(r[0]),
            src_chunk_id=int(r[1]) if r[1] is not None else None,
            relation=str(r[2]),
        )
        for r in rows
    }


def live_evidence_count(conn: Any, hub_ref_id: int) -> int:
    """How many live evidence edges ``hub_ref_id`` carries — the
    "would this removal strand the hub at zero?" guard's input."""
    return len(live_evidence_handles(conn, hub_ref_id))


#: Cap on each stored setup text (``claim_setup`` / ``passage_setup``) in a
#: judge memo, log entry or edge meta.
JUDGE_SETUP_CHARS = 300


def judgement_fields(
    *,
    claim_setup: str | None = None,
    passage_setup: str | None = None,
    same_setup: bool | str | None = None,
    primary: bool | None = None,
    terminal: bool | None = None,
    llm_request_hash: str | None = None,
) -> dict[str, Any]:
    """The judge's reasoning, as the optional keys a memo / log entry / edge
    meta carries beside the verdict. Only fields the judge actually returned
    appear (an empty setup text or ``None`` is omitted, so an entry written
    before these fields existed reads the same as one without them); each
    setup text is capped at :data:`JUDGE_SETUP_CHARS`."""
    out: dict[str, Any] = {}
    for key, text in (("claim_setup", claim_setup), ("passage_setup", passage_setup)):
        if isinstance(text, str) and text.strip():
            out[key] = text.strip()[:JUDGE_SETUP_CHARS]
    # Normalised so every judge path stores the same shapes: ``same_setup``
    # is a bool or "unclear"; ``primary`` / ``terminal`` are bools. Anything
    # else (a stringified "true", a number) is dropped, not guessed at.
    if isinstance(same_setup, bool):
        out["same_setup"] = same_setup
    elif isinstance(same_setup, str) and same_setup.strip().lower() == "unclear":
        out["same_setup"] = "unclear"
    if isinstance(primary, bool):
        out["primary"] = primary
    if isinstance(terminal, bool):
        out["terminal"] = terminal
    if isinstance(llm_request_hash, str) and llm_request_hash:
        # ``llm_call_log.request_hash`` of the call that produced the verdict
        # (the replayable prompt in ``llm_blob``); absent when nothing was logged.
        out["llm_request_hash"] = llm_request_hash
    return out


#: Keys a log entry already carries as top-level judge fields — dropped from
#: its ``removed_meta`` (:func:`cap_removed_meta`).
_ENTRY_JUDGE_KEYS = frozenset(
    {"claim_setup", "passage_setup", "same_setup", "primary", "terminal"}
)


def cap_removed_meta(meta: dict[str, Any] | None) -> dict[str, Any]:
    """A deleted link's ``meta`` as kept in a log entry: the judge keys the
    entry already carries at top level are dropped, and every string value
    (nested ones too) is cut at :data:`JUDGE_SETUP_CHARS`."""

    def _cap(value: Any) -> Any:
        if isinstance(value, str):
            return value[:JUDGE_SETUP_CHARS]
        if isinstance(value, dict):
            return {k: _cap(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_cap(v) for v in value]
        return value

    return {k: _cap(v) for k, v in (meta or {}).items() if k not in _ENTRY_JUDGE_KEYS}


def reground_log_entry(
    *,
    src_ref_id: int,
    src_chunk_id: int | None,
    relation: str,
    verdict: str,
    reason: str,
    action: str,
    sha: str | None = None,
    handle: str | None = None,
    claim_setup: str | None = None,
    passage_setup: str | None = None,
    same_setup: bool | str | None = None,
    primary: bool | None = None,
    terminal: bool | None = None,
    llm_request_hash: str | None = None,
    removed_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one :data:`META_REGROUND_LOG` record.

    The spec's four required fields are ``edge`` / ``verdict`` / ``reason``
    / ``sha``; the structured ``src_ref_id``/``src_chunk_id``/``relation``
    triple rides along so the log is queryable without re-parsing
    ``edge``, and ``action`` distinguishes what actually happened
    (``removed`` / ``reattached-disputes`` / ``added`` / ``withheld``)
    from what was judged. The optional judge fields
    (:func:`judgement_fields`) are present only when the judge returned
    them, so older entries stay readable; ``removed_meta`` is the deleted
    link's own ``meta`` for a ``removed`` action (the edge is gone, this is
    all that is left of its verdict).
    """
    edge = handle or (
        f"ref:{src_ref_id}"
        if src_chunk_id is None
        else f"ref:{src_ref_id}#chunk:{src_chunk_id}"
    )
    return {
        "at": datetime.now(UTC).isoformat(),
        "edge": edge,
        "src_ref_id": src_ref_id,
        "src_chunk_id": src_chunk_id,
        "relation": relation,
        "verdict": verdict,
        "reason": reason,
        "action": action,
        "sha": sha,
        **judgement_fields(
            claim_setup=claim_setup,
            passage_setup=passage_setup,
            same_setup=same_setup,
            primary=primary,
            terminal=terminal,
            llm_request_hash=llm_request_hash,
        ),
        **(
            {"removed_meta": capped}
            if removed_meta and (capped := cap_removed_meta(removed_meta))
            else {}
        ),
    }


def append_reground_log(
    store: Store,
    hub_ref_id: int,
    entries: list[dict[str, Any]],
    *,
    conn: Any = None,
) -> None:
    """Append ``entries`` to ``meta.reground_log``, truncating to the
    newest :data:`REGROUND_LOG_MAX`.

    Read-modify-write on ``meta`` (``update_ref``'s ``meta_patch`` merges
    only top-level, so the list is rebuilt whole) — the row is therefore
    locked ``FOR UPDATE`` before the read: two concurrent appends
    serialize, and the second extends the list the first committed rather
    than overwriting it (gr693791 residual 5 — the memo races are closed
    in code now, not just by the one-host enablement rule). A vanished hub
    is a silent no-op, not a raise — the log is an audit nicety, never
    worth failing a removal that already happened.
    """
    if not entries:
        return

    def _do(c: Any) -> None:
        row = c.execute(
            "SELECT meta FROM refs WHERE ref_id = %s AND retired_at IS NULL FOR UPDATE",
            (hub_ref_id,),
        ).fetchone()
        if row is None:
            return
        existing = list(dict(row[0] or {}).get(META_REGROUND_LOG) or [])
        existing.extend(entries)
        store.update_ref(
            hub_ref_id,
            meta_patch={META_REGROUND_LOG: existing[-REGROUND_LOG_MAX:]},
            conn=c,
        )

    if conn is not None:
        _do(conn)
        return
    with store.tx() as c:
        _do(c)


class WouldStrandHub(BadInput):
    """Raised by :func:`remove_evidence` when the removal would take a
    claim hub to **zero** live evidence edges and the caller did not pass
    ``allow_last=True``.

    A hub SHOULD be allowed to reach zero (that's how "questionable" is
    expressed — emergent ``unverified`` via ``.trust``), but only as a
    deliberate, authorized RETIRE, never the accidental residue of a
    half-applied add-first prune plan (gr693791 —
    two hubs really were pruned to zero this way before a human caught it).
    The door refuses by default; the caller has to say so out loud.
    """


@trust_door("computed")
def remove_evidence(
    store: Store,
    *,
    hub_ref_id: int,
    src_ref_id: int,
    role: str,
    src_chunk_id: int | None = None,
    reason: str,
    verdict: str = "PRUNE",
    claim_sha: str | None = None,
    handle: str | None = None,
    conn: Any = None,
    allow_last: bool = False,
    log: bool = True,
    judged: dict[str, Any] | None = None,
) -> int:
    """Remove one ``source --role--> hub`` evidence edge. Returns the
    number of rows deleted (``0`` when the edge was already gone).

    The removal counterpart of :func:`attach_evidence`, and the only
    sanctioned way to drop a :data:`HUB_ROLES` edge. Guards, in order:
    ``role`` in :data:`HUB_ROLES`; ``hub_ref_id`` a live ``TAPROOT:claim``
    finding; unless ``allow_last=True``, the hub must still carry ≥1 live
    edge after removal, else :class:`WouldStrandHub` raises **inside the
    transaction**.

    The strand guard takes the hub's ``refs`` row ``FOR UPDATE`` before
    counting live edges: two concurrent removals of *different* edges on
    the same hub serialize, and the second sees the first's committed
    ``DELETE`` — so the pair can no longer both pass the count and strand
    the hub (gr693791 residual 5). Each removal runs in its own
    transaction, so the lock is held only for the guard + delete, never
    across a slow call; same-transaction callers
    (:func:`reattach_as_disputes`) already hold the row lock and Postgres
    grants it re-entrantly.

    Then a chunk-id-exact ``DELETE`` (``dst_chunk_id IS NULL`` — every
    :data:`HUB_ROLES` edge lands on the hub itself, never a chunk of it).
    Deliberately not ``store.remove_link``: that door resolves its
    endpoint from an ``ord``, and a stale/renumbered/retired grounding
    chunk would silently match nothing; ``links`` also carries no
    retraction-ripple hook for these relations
    (``store._argument_ops.RETRACTION_RELATIONS``), so going direct
    bypasses nothing.

    ``log=True`` (default) appends a :func:`reground_log_entry` to
    :data:`META_REGROUND_LOG` — a hard delete that records nothing is
    exactly the un-auditable removal this door exists to prevent; only a
    caller writing its own richer entry (the disputes re-attach below)
    passes ``log=False``. ``judged`` (:func:`judgement_fields`) rides on
    that entry.
    """
    if role not in HUB_ROLES:
        raise BadInput(
            f"invalid evidence role: {role!r}",
            options=sorted(HUB_ROLES),
            next=f"role must be one of {sorted(HUB_ROLES)}",
        )

    def _do(c: Any) -> int:
        if not _is_claim_hub(hub_ref_id, conn=c):
            raise BadInput(
                f"hub_ref_id={hub_ref_id} is not a TAPROOT:claim finding",
                next=(
                    "evidence edges (and their removal) belong to claim hubs — "
                    "pick a TAPROOT:claim finding"
                ),
            )
        # Lock the hub row before the strand arithmetic (gr693791 residual
        # 5): the guard counts live edges, so the count must be serialized
        # against a concurrent removal committing between our read and our
        # delete.
        c.execute(
            "SELECT 1 FROM refs WHERE ref_id = %s FOR UPDATE",
            (hub_ref_id,),
        )
        live = live_evidence_handles(c, hub_ref_id)
        target = EvidenceHandle(
            src_ref_id=src_ref_id, src_chunk_id=src_chunk_id, relation=role
        )
        if target not in live:
            return 0
        if not allow_last and len(live) <= 1:
            raise WouldStrandHub(
                f"removing {role} edge (src_ref_id={src_ref_id}, "
                f"src_chunk_id={src_chunk_id}) would leave hub "
                f"{hub_ref_id} with zero evidence edges",
                next=(
                    "attach the replacement primary FIRST and confirm it "
                    "committed, or pass allow_last=True if this is an "
                    "authorized retire"
                ),
            )
        cur = c.execute(
            "DELETE FROM links WHERE dst_ref_id = %s AND dst_chunk_id IS NULL "
            "AND src_ref_id = %s AND src_chunk_id IS NOT DISTINCT FROM %s "
            "AND relation = %s RETURNING meta",
            (hub_ref_id, src_ref_id, src_chunk_id, role),
        )
        deleted = cur.fetchall()
        n = len(deleted)
        removed_meta = dict(deleted[0][0] or {}) if deleted else None
        if n and log:
            append_reground_log(
                store,
                hub_ref_id,
                [
                    reground_log_entry(
                        src_ref_id=src_ref_id,
                        src_chunk_id=src_chunk_id,
                        relation=role,
                        verdict=verdict,
                        reason=reason,
                        action="removed",
                        sha=claim_sha,
                        handle=handle,
                        removed_meta=removed_meta,
                        **(judged or {}),
                    )
                ],
                conn=c,
            )
        return n

    if conn is not None:
        return _do(conn)
    with store.tx() as c:
        return _do(c)


@trust_door("computed")
def reattach_as_disputes(
    store: Store,
    *,
    hub_ref_id: int,
    src_ref_id: int,
    src_chunk_id: int | None = None,
    from_role: str = "corroborates",
    reason: str,
    claim_sha: str | None = None,
    handle: str | None = None,
    meta: dict[str, Any] | None = None,
    set_by: str = "system",
    conn: Any = None,
    judged: dict[str, Any] | None = None,
) -> bool:
    """Convert one evidence edge from ``from_role`` to a non-blocking
    ``disputes`` open question. Returns ``True`` when the ``disputes`` edge
    is committed.

    The contradictor path (taproot evidence relations, ADR 0073; repointed
    by docs/backlog/disputes-edge-nonblocking-disagreement.md D3): a passage
    with primary content running counter to the claim is the most
    informative edge a hub can hold — it must never be plain-dropped by the
    prune stage. But an LLM judge's verdict is not an adjudication
    (``contradicts`` is Part 2 only, adjudication-derived), so this door no
    longer writes a :data:`HUB_ROLES` evidence edge at all: it writes a
    **plain** ``source --disputes--> hub`` link (:func:`store.add_link`,
    not :func:`attach_evidence`) — the same non-blocking-question shape a
    claim-pair ``disputes`` edge carries, just paper→hub instead of
    hub→hub. This door **adds first**: the ``disputes`` edge goes in and is
    read back from ``links`` directly (never trusting the write's return,
    and never via :func:`live_evidence_handles` — ``disputes`` is not a
    :data:`HUB_ROLES` relation, so that reader can't see it); only a
    confirmed re-attach releases the old edge's removal. A missed read-back
    leaves the old edge and returns ``False``.

    Both halves run in ONE transaction — unlike the applier's
    cross-transaction add->prune pairing, these two writes are two faces of
    one decision: rolling them back together can never strand the hub,
    whereas committing the removal without the re-attach can.
    ``allow_last=True`` on the removal is therefore safe and necessary
    *and* semantically correct here: the ``disputes`` edge carries no
    evidence flow, so a hub whose only support was judged contradicting
    SHOULD end up at zero live :data:`HUB_ROLES` edges and look
    unsupported — that's the honest read of "the only thing backing this
    claim turned out to argue against it," not a bug to route around.
    """

    def _do(c: Any) -> bool:
        validated = validate_relation("disputes", store=store)
        store.add_link(
            src_ref_id=src_ref_id,
            dst_ref_id=hub_ref_id,
            relation=validated,
            meta=meta,
            set_by=set_by,
            conn=c,
        )
        committed = c.execute(
            "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s "
            "AND relation = %s",
            (src_ref_id, hub_ref_id, validated),
        ).fetchone()
        if committed is None:
            log.warning(
                "taproot: disputes re-attach for hub %s src %s did not read "
                "back — leaving the %s edge in place",
                hub_ref_id,
                src_ref_id,
                from_role,
            )
            return False
        removed = remove_evidence(
            store,
            hub_ref_id=hub_ref_id,
            src_ref_id=src_ref_id,
            src_chunk_id=src_chunk_id,
            role=from_role,
            reason=reason,
            verdict="CONTRADICTS",
            claim_sha=claim_sha,
            handle=handle,
            conn=c,
            allow_last=True,
            log=False,
        )
        append_reground_log(
            store,
            hub_ref_id,
            [
                reground_log_entry(
                    src_ref_id=src_ref_id,
                    src_chunk_id=src_chunk_id,
                    relation=from_role,
                    verdict="CONTRADICTS",
                    reason=reason,
                    action=(
                        "reattached-disputes"
                        if removed
                        else "reattached-disputes (no prior edge)"
                    ),
                    sha=claim_sha,
                    handle=handle,
                    **(judged or {}),
                )
            ],
            conn=c,
        )
        return True

    if conn is not None:
        return _do(conn)
    with store.tx() as c:
        return _do(c)


@trust_door("computed")
def remove_disputes(
    store: Store,
    *,
    hub_ref_id: int,
    link_id: int,
    reason: str,
    judged: dict[str, Any] | None = None,
    llm_request_hash: str | None = None,
    claim_sha: str | None = None,
    verdict: str = "NOT-CONTRADICTS",
    conn: Any = None,
) -> int:
    """Delete one ``source --disputes--> hub`` link a re-audit found was not a
    real contradiction, and log it. Returns the number of rows deleted (``0``
    when no such link exists — nothing is logged then).

    Keyed on ``link_id``, not the paper: one paper can dispute a hub from
    several chunks, each its own link, and the re-audit judges each passage
    separately.

    The delete (``DELETE … RETURNING meta``) and the log append share one
    transaction; the log entry's action is exactly ``"disputes removed
    (re-audit)"`` — the prefix :func:`reground_counts` counts as *removed*.
    ``judged`` (:func:`judgement_fields`) and ``llm_request_hash`` are the
    re-audit's own reasoning; the deleted link's meta rides along, capped
    (:func:`cap_removed_meta`), as ``removed_meta``. This door does not undo
    the hub demotion the filed ``disputes`` caused — there is no automatic
    re-promotion (``nanopub.demote`` only reopens); that stays a human step.
    """

    def _do(c: Any) -> int:
        if not _is_claim_hub(hub_ref_id, conn=c):
            raise BadInput(
                f"hub_ref_id={hub_ref_id} is not a TAPROOT:claim finding",
                next="disputes belong to claim hubs — pick a TAPROOT:claim finding",
            )
        deleted = c.execute(
            "DELETE FROM links WHERE link_id = %s AND dst_ref_id = %s "
            "AND relation = 'disputes' RETURNING src_ref_id, src_chunk_id, meta",
            (link_id, hub_ref_id),
        ).fetchone()
        if deleted is None:
            return 0
        src_ref_id, src_chunk_id, removed = deleted
        fields = {**(judged or {})}
        if llm_request_hash:
            fields["llm_request_hash"] = llm_request_hash
        append_reground_log(
            store,
            hub_ref_id,
            [
                reground_log_entry(
                    src_ref_id=src_ref_id,
                    src_chunk_id=src_chunk_id,
                    relation="disputes",
                    verdict=verdict,
                    reason=reason,
                    action="disputes removed (re-audit)",
                    sha=claim_sha,
                    removed_meta=dict(removed or {}),
                    **fields,
                )
            ],
            conn=c,
        )
        return 1

    if conn is not None:
        return _do(conn)
    with store.tx() as c:
        return _do(c)


def link_claims(
    store: Store,
    *,
    from_hub_ref_id: int,
    to_hub_ref_id: int,
    relation: str = "refines",
    set_by: str = "agent",
    meta: dict[str, Any] | None = None,
    conn: Any = None,
) -> bool:
    """Write one hub ``--relation--> hub`` advisory claim-link. Returns
    ``True`` if a new edge was written, ``False`` if it already existed.

    ``relation`` must be one of :data:`CLAIM_LINK_RELATIONS` (``refines``,
    ``conjunct-of``, ``disputes``, ``explains``) and a registered relation
    (:func:`validate_relation`). ``explains`` points explaining hub ->
    explained hub (``from`` = the mechanism, ``to`` = the effect) and may not
    close a cycle of ``explains`` edges (:class:`BadInput`).
    **Both** endpoints must be live ``TAPROOT:claim`` findings, and differ
    (a hub can't link to itself).

    The single write door for claim->claim links, sibling of
    :func:`attach_evidence` for paper->hub edges. Unlike evidence, a
    claim-link carries **no evidence flow** — hubs keep their own
    paper->hub edges. The fisheye Claims ring (:mod:`precis.utils.refeye`)
    surfaces only ``refines`` today; ``conjunct-of`` isn't rendered there
    yet (``docs/backlog/fisheye-conjunct-of-surfacing.md``). Idempotent: an
    identical ``(from, to, relation)`` edge is a no-op returning ``False``.
    """
    if relation not in CLAIM_LINK_RELATIONS:
        raise BadInput(
            f"invalid claim-link relation: {relation!r}",
            options=sorted(CLAIM_LINK_RELATIONS),
            next=f"relation must be one of {sorted(CLAIM_LINK_RELATIONS)}",
        )
    if from_hub_ref_id == to_hub_ref_id:
        raise BadInput(
            f"a claim hub cannot {relation} itself (ref_id={from_hub_ref_id})",
            next="from and to must be two distinct claim hubs",
        )
    # FK/vocab pre-flight (raises BadInput on an unregistered slug).
    validated = validate_relation(relation, store=store)

    def _do(c: Any) -> bool:
        for ref_id, label in ((from_hub_ref_id, "from"), (to_hub_ref_id, "to")):
            if not _is_claim_hub(ref_id, conn=c):
                raise BadInput(
                    f"{label}_hub_ref_id={ref_id} is not a TAPROOT:claim finding",
                    next=(
                        "claim-links join two claim hubs — mint the sharper "
                        "claim as its own hub (precis taproot mint) first"
                    ),
                )
        if validated == "disputes":
            src_type = _hub_claim_type(from_hub_ref_id, conn=c)
            if not policy_for(src_type).disputes_counterparty:
                raise BadInput(
                    f"a {src_type} hub (fi{from_hub_ref_id}) cannot dispute "
                    "another claim — it states the common case, which never "
                    "contradicts a specific result",
                    next=(
                        "link the specific claim to it with relation='refines' "
                        "instead; reclassify on /claim/<head> if the type is wrong"
                    ),
                )
        existing = c.execute(
            "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s "
            "AND relation = %s",
            (from_hub_ref_id, to_hub_ref_id, validated),
        ).fetchone()
        if existing is not None:
            return False
        # Walked on the caller's connection so explains edges written earlier
        # in the same open transaction are seen. Concurrent writers in other
        # transactions can still race a cycle in — acceptable for an advisory
        # edge.
        if validated == EXPLAINS_RELATION and to_hub_ref_id in store.ancestors(
            EXPLAINS_RELATION, from_hub_ref_id, conn=c
        ):
            raise BadInput(
                f"fi{from_hub_ref_id} --explains--> fi{to_hub_ref_id} would "
                "close an explains cycle (the target already explains the "
                "source, directly or through a chain)",
                next="explains is directed mechanism -> effect; check the "
                "direction of the pair",
            )
        # ``claim_link_door``: under a machine-writer context the
        # machine-edge gate in ``add_link`` would route this ``explains``
        # write straight back here — the marker tells it this door already
        # ran the hub/cycle checks. ``meta`` carries the machine writer's
        # annotation (model/prompt_version/run_id/why) the gate requires.
        with claim_link_door():
            store.add_link(
                src_ref_id=from_hub_ref_id,
                dst_ref_id=to_hub_ref_id,
                relation=validated,
                set_by=set_by,
                meta=meta,
                conn=c,
            )
        log.info(
            "taproot: linked hub %s --%s--> hub %s",
            from_hub_ref_id,
            validated,
            to_hub_ref_id,
        )
        return True

    if conn is not None:
        return _do(conn)
    with store.tx() as c:
        return _do(c)


#: The relation a hypothesis hub carries to each artifact that provoked it
#: (migration 0135). Motivation, **not** evidence: it never flows support,
#: and :mod:`precis.workers.hub_refine` must never widen along it.
MOTIVATION_RELATION = "motivated-by"

#: Kinds a hypothesis may name as a motivator. Papers and patents (the
#: :data:`EVIDENCE_SRC_KINDS` sources) plus other claim hubs — a conjecture
#: can be provoked by a passage nobody ever minted as a claim, which is why
#: this is wider than :func:`link_claims`' hub↔hub contract. Also a
#: ``structure`` — an instrument measurement is an observation a hypothesis
#: can be provoked by, same as a paper — and a ``pathway`` (a computed
#: reaction pathway), counted the same way. Memories and quests are deliberately
#: absent: a dream may *think* with its own prior notes, but a signed
#: artifact cites sources, and a note is not one — and a quest is a
#: container, not an observation.
MOTIVATION_SRC_KINDS: frozenset[str] = frozenset(
    {"paper", "patent", "finding", "structure", "pathway"}
)


def attach_motivation(
    store: Store,
    *,
    hub_ref_id: int,
    motivator_ref_id: int,
    meta: dict[str, Any] | None = None,
    set_by: str = "agent",
    conn: Any = None,
) -> bool:
    """Write one ``hub --motivated-by--> artifact`` edge. Returns ``True`` if
    a new edge was written, ``False`` if it already existed.

    The graph form of a ``hypothesis`` nanopub's provenance — mirrors
    ``prov:wasDerivedFrom``/``precis:motivatedBy``
    (:func:`precis.nanopub.assemble._provenance`), hub -> motivator.

    Third taproot write door, beside :func:`attach_evidence` (paper->hub
    support) and :func:`link_claims` (hub<->hub advisory). Keeping
    motivation out of :data:`HUB_ROLES` is load-bearing: ``hub_refine``
    widens a claim by searching for supporting evidence, and aiming that at
    a conjecture makes a confirmation engine of it
    (`me691969`) — a motivator prompted the
    guess, never supports it.

    ``meta['source_handle']`` grounds the edge at a specific passage,
    materialised as ``dst_chunk_id`` (motivator on the *destination* side —
    mirrors an evidence edge's ``src_pos``). Idempotent on ``(hub,
    motivator, relation)``.
    """
    if hub_ref_id == motivator_ref_id:
        raise BadInput(
            f"a hypothesis cannot be motivated by itself (ref_id={hub_ref_id})",
            next="name a paper, patent, a different claim hub, a structure, or a pathway",
        )
    validated = validate_relation(MOTIVATION_RELATION, store=store)

    def _do(c: Any) -> bool:
        if not _is_claim_hub(hub_ref_id, conn=c):
            raise BadInput(
                f"hub_ref_id={hub_ref_id} is not a TAPROOT:claim finding",
                next="motivation edges hang off a claim hub",
            )
        src = store.fetch_refs_by_ids([motivator_ref_id]).get(motivator_ref_id)
        if src is None or src.kind not in MOTIVATION_SRC_KINDS:
            kind_desc = "unknown" if src is None else src.kind
            raise BadInput(
                f"motivator_ref_id={motivator_ref_id} is a {kind_desc!r} ref",
                options=sorted(MOTIVATION_SRC_KINDS),
                next=(
                    "a hypothesis is motivated by a paper, a patent, another "
                    "claim hub, a measured structure, or a pathway"
                ),
            )
        existing = c.execute(
            "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s "
            "AND relation = %s",
            (hub_ref_id, motivator_ref_id, validated),
        ).fetchone()
        if existing is not None:
            return False
        # `_grounding_chunk_ord` is named for the evidence path but is
        # generic: it resolves meta['source_handle'] and refuses a chunk
        # belonging to any ref other than the one named. Here that ref is the
        # motivator, which lands on dst_pos rather than src_pos.
        dst_pos = _grounding_chunk_ord(store, paper_ref_id=motivator_ref_id, meta=meta)
        store.add_link(
            src_ref_id=hub_ref_id,
            dst_ref_id=motivator_ref_id,
            dst_pos=dst_pos,
            relation=validated,
            meta=meta,
            set_by=set_by,
            conn=c,
        )
        log.info(
            "taproot: hub %s --%s--> %s (%s)",
            hub_ref_id,
            validated,
            motivator_ref_id,
            "passage" if dst_pos is not None else "ref-level",
        )
        return True

    if conn is not None:
        return _do(conn)
    with store.tx() as c:
        return _do(c)


#: The relation :func:`merge_hubs` writes from the retired loser to the
#: winner to record a collapse (requirement 6, docs/backlog/claim-hub-merge-
#: door.md). Reused, not invented: it is exactly the relation
#: ``precis taproot refine`` / :func:`link_claims` already writes for
#: "source hub is subsumed by target hub" (its default ``relation="refines"``)
#: — a merge collapse is the limit case of a refine (the loser contributes
#: nothing a reader can't already get from the winner). Deliberately **not**
#: ``supersedes``/``superseded-by``: those are live in the ``relations``
#: table but reserved for **nanopub artifact** versioning
#: (``nanopub_publish``'s state machine / the mirror ops that derive
#: ``retracted_by``/``superseded_by`` from that edge) — overloading them for
#: hub *identity* collapse would make a nanopub-artifact reader see a claim
#: hub in its supersession graph that was never itself published. Also
#: deliberately not ``meta.superseded_by`` (the cross-kind soft-delete
#: tombstone :meth:`~precis.store.Store.follow_supersede` transparently
#: redirects universal-handle resolution through, used by paper dedup /
#: memory consolidation) for the same reason — same word, different job;
#: stamping it here would make a `fi<loser>` handle silently resolve as the
#: winner post-merge, which is a *bigger* behavior change than this door was
#: asked to make (open question, not decided here — see the module's
#: ``merge_hubs`` docstring "Known gap").
MERGE_COLLAPSE_RELATION = "refines"


@dataclass(frozen=True)
class MergeEdge:
    """One ``links`` row touching the loser hub in a :func:`merge_hubs`
    plan, and what the merge did (or would do, under ``dry_run=True``)
    with it.

    ``direction`` is relative to the **loser**: ``"outbound"`` means the
    loser was ``src_ref_id`` (repointing moves ``src_ref_id`` to the
    winner); ``"inbound"`` means the loser was ``dst_ref_id`` (repointing
    moves ``dst_ref_id``). ``other_ref_id`` is the edge's non-loser
    endpoint.
    """

    link_id: int
    relation: str
    direction: Literal["outbound", "inbound"]
    other_ref_id: int
    src_chunk_id: int | None
    dst_chunk_id: int | None
    meta: dict[str, Any]
    action: Literal["repoint", "drop_redundant", "drop_self_loop"]
    #: Set only when ``action == "drop_redundant"`` — the winner-side
    #: ``link_id`` this edge would collide with after repointing.
    duplicate_of_link_id: int | None = None


@dataclass(frozen=True)
class MergeCiteRewrite:
    """One live draft chunk whose prose cites the loser hub as
    ``[fi<loser>]`` and what the merge rewrites it to."""

    chunk_id: int
    handle: str
    draft_ref_id: int
    old_text: str
    new_text: str


def rewrite_fi_cites(text: str, loser_ref_id: int, winner_ref_id: int) -> str:
    """Repoint loser cites and keep one winner per run of adjacent cite groups.

    Prefer keeping the winner in a group with other handles so a redundant
    singleton can be dropped. Prose and blank lines end the run.
    """
    loser, winner = f"fi{loser_ref_id}", f"fi{winner_ref_id}"
    group = rf"\[{CITE_HANDLE}(?:{CITE_LIST_SEP}{CITE_HANDLE})*\]"

    def rewrite_run(match: re.Match[str]) -> str:
        # Split out each group and retain both kinds of original separator.
        run = re.split(rf"({group})", match.group())
        groups = [re.split(rf"({CITE_LIST_SEP})", cite[1:-1]) for cite in run[1::2]]
        winner_group = None
        for index, parts in enumerate(groups):
            handles = parts[::2]
            if loser in handles or winner in handles:
                if winner_group is None:
                    winner_group = index
                if any(handle not in (loser, winner) for handle in handles):
                    winner_group = index
                    break

        rewritten: list[str] = []
        for index, parts in enumerate(groups):
            kept: list[str] = []
            for offset in range(0, len(parts), 2):
                handle = parts[offset]
                if handle in (loser, winner):
                    if index != winner_group or winner in kept:
                        continue
                    handle = winner
                if kept:
                    kept.append(parts[offset - 1])
                kept.append(handle)
            if kept:
                if rewritten:
                    rewritten.append(run[2 * index])
                rewritten.append(f"[{''.join(kept)}]")
        return "".join(rewritten)

    # A hard break (two spaces or a backslash before the newline) ends the run.
    gap = r"(?:[ \t]*|[ \t]?\r?\n[ \t]*)"
    return re.sub(rf"{group}(?:{gap}{group})*", rewrite_run, text)


def _plan_cite_rewrites(
    conn: Any, *, loser_ref_id: int, winner_ref_id: int
) -> list[MergeCiteRewrite]:
    """Every live draft chunk (no LIMIT) citing the loser. A chunk with no
    ``handle`` (the edit primitive's address) is skipped, so ``retire_ref``'s
    cited-finding guard still refuses it loudly."""
    rows = conn.execute(
        "SELECT c.chunk_id, c.handle, c.ref_id, c.text "
        "FROM chunks c JOIN refs r ON r.ref_id = c.ref_id "
        "WHERE c.retired_at IS NULL AND c.ord >= 0 AND r.retired_at IS NULL "
        "AND r.kind = 'draft' AND c.handle IS NOT NULL AND c.text ~ %s "
        "ORDER BY c.ref_id, c.chunk_id",
        (fi_cite_pattern(loser_ref_id),),
    ).fetchall()
    return [
        MergeCiteRewrite(
            chunk_id=int(cid),
            handle=str(handle),
            draft_ref_id=int(ref_id),
            old_text=text,
            new_text=rewrite_fi_cites(text, loser_ref_id, winner_ref_id),
        )
        for cid, handle, ref_id, text in rows
    ]


def plan_cite_rewrites(
    conn: Any, *, old_ref_id: int, new_ref_id: int
) -> list[MergeCiteRewrite]:
    """Every live draft chunk citing ``[fi<old_ref_id>]`` and its text with
    the cite moved to ``fi<new_ref_id>`` — the merge's plan, shared with the
    hub retirement procedure (gr760607)."""
    return _plan_cite_rewrites(conn, loser_ref_id=old_ref_id, winner_ref_id=new_ref_id)


def _lock_cite_drafts(conn: Any, draft_ref_ids: Iterable[int]) -> None:
    """Lock the parent draft rows of a cite-rewrite set ``FOR UPDATE`` in
    ``ref_id`` order after callers have taken their finding locks."""
    conn.execute(
        "SELECT 1 FROM refs WHERE ref_id = ANY(%s) ORDER BY ref_id FOR UPDATE",
        (sorted({int(d) for d in draft_ref_ids}),),
    )


def apply_cite_rewrites(
    store: Store,
    conn: Any,
    rewrites: list[MergeCiteRewrite],
    *,
    source: dict[str, Any],
) -> list[MergeCiteRewrite]:
    """Write planned cite rewrites on ``conn`` through the draft store's
    edit primitive: sha bump, ``edited`` chunk_event, derived rows
    re-derive on the sha change. A chunk edited since the plan read it
    fails the write rather than being overwritten.

    Each rewrite's parent draft row is locked ``FOR UPDATE`` (all of them
    up front, in ``ref_id`` order — :func:`_lock_cite_drafts`) and its
    liveness rechecked first: a draft soft-deleted (``refs.retired_at``)
    after the plan ran — the bare ``retire_ref`` door retires the ref
    without touching its chunks — leaves the chunk's own ``retired_at``
    and text untouched, so the edit primitive's checks can't see it,
    while its cites stop counting as live. The rewrite is dropped rather
    than written into dead prose. Returns the rewrites actually applied,
    so a caller reporting the run can name the skipped ones."""
    _lock_cite_drafts(conn, (rw.draft_ref_id for rw in rewrites))
    applied: list[MergeCiteRewrite] = []
    for rw in rewrites:
        row = conn.execute(
            "SELECT retired_at FROM refs WHERE ref_id = %s FOR UPDATE",
            (rw.draft_ref_id,),
        ).fetchone()
        if row is None or row[0] is not None:
            continue
        store.drafts.edit_text_in_tx(
            conn,
            rw.handle,
            rw.new_text,
            base_sha=content_sha(rw.old_text),
            source=source,
        )
        applied.append(rw)
    return applied


@dataclass(frozen=True)
class MergeBlockedEdge:
    """One loser edge :func:`link_claims` would refuse on the winner, named
    as it stands today: the repointed edge does not exist, so it is never
    the one shown (gr754451)."""

    link_id: int
    src_ref_id: int
    dst_ref_id: int
    relation: str
    reason: str

    @property
    def remove_call(self) -> str:
        """The MCP call that removes this edge."""
        return (
            f"link(kind='finding', id='fi{self.src_ref_id}', "
            f"target='fi{self.dst_ref_id}', rel='{self.relation}', "
            "mode='remove')"
        )

    def __str__(self) -> str:
        return (
            f"link {self.link_id}: fi{self.src_ref_id} --{self.relation}--> "
            f"fi{self.dst_ref_id} {self.reason}"
        )


@dataclass(frozen=True)
class MergePlan:
    """:func:`merge_hubs`'s full plan — the same object is returned for a
    dry run (nothing applied) and a real run (exactly what was applied),
    so the CLI has one formatter for both (requirement 8, merge-door doc).
    """

    loser_ref_id: int
    winner_ref_id: int
    #: True iff the loser was already retired with a recorded collapse
    #: link to this exact winner — a no-op re-run (requirement 7).
    #: ``edges``/``can_merge``/``block_reason`` are meaningless when this
    #: is True (nothing left to compute).
    already_merged: bool
    #: False iff either side is past ``candidate`` in ``nanopub_publish``
    #: (requirement 5) or ``blocked_edges`` is non-empty — the merge is
    #: refused. Always True when ``already_merged`` is True.
    can_merge: bool
    block_reason: str | None
    edges: list[MergeEdge]
    #: Live draft chunks whose ``[fi<loser>]`` cites the merge rewrites to
    #: the winner (gr265228). A dry run lists the proposal; a real run lists
    #: only the rewrites :func:`apply_cite_rewrites` wrote — a draft
    #: retired after planning is skipped, so it is absent here.
    cite_rewrites: list[MergeCiteRewrite] = field(default_factory=list)
    #: The loser edges :func:`link_claims` would refuse on the winner
    #: (gr754451); each is also part of ``block_reason``.
    blocked_edges: list[MergeBlockedEdge] = field(default_factory=list)
    #: Which sides carry a ``nanopub_publish`` state past ``'candidate'``
    #: (the publish-state block); the supersede pointer's direction reads
    #: these.
    loser_past_candidate: bool = False
    winner_past_candidate: bool = False

    @property
    def blocked_by_edges_only(self) -> bool:
        """Refused, and only because of ``blocked_edges``."""
        return bool(self.blocked_edges) and self.block_reason == "; ".join(
            map(str, self.blocked_edges)
        )


def _publish_states_past_candidate(conn: Any, ref_id: int) -> list[str]:
    """The distinct ``nanopub_publish.state`` values recorded for
    ``ref_id`` that are not ``'candidate'`` — empty when the hub never
    entered the publish flow, or every row is still ``candidate``. **Any**
    non-candidate row blocks a merge (requirement 5), including a
    terminal ``superseded``/``retracted``/``rejected`` one: those still
    mean an immutable ``nanopub_artifacts`` row exists (or, for
    ``rejected``, that a human reviewed this exact claim string) keyed to
    this ``claim_ref_id`` — merging the hub away would orphan that
    history's referent."""
    rows = conn.execute(
        "SELECT DISTINCT state FROM nanopub_publish "
        "WHERE claim_ref_id = %s AND state != 'candidate'",
        (ref_id,),
    ).fetchall()
    return sorted(str(r[0]) for r in rows)


def _collapse_recorded(conn: Any, *, loser_ref_id: int, winner_ref_id: int) -> bool:
    """True iff the loser already carries the :data:`MERGE_COLLAPSE_RELATION`
    edge to this exact winner — the idempotency check (requirement 7)."""
    row = conn.execute(
        "SELECT 1 FROM links WHERE src_ref_id = %s AND dst_ref_id = %s "
        "AND relation = %s LIMIT 1",
        (loser_ref_id, winner_ref_id, MERGE_COLLAPSE_RELATION),
    ).fetchone()
    return row is not None


def _repoint_refusal(
    store: Store,
    conn: Any,
    *,
    relation: str,
    outbound: bool,
    other_ref_id: int,
    loser_ref_id: int,
    winner_ref_id: int,
) -> str | None:
    """Why :func:`link_claims` would refuse this loser edge once repointed
    onto the winner, or ``None``. Mirrors its two relation checks: the
    ``disputes`` source policy, and the ``explains`` cycle guard with loser
    and winner read as the one node they become (gr754451)."""
    if relation == "disputes" and outbound:
        winner_type = _hub_claim_type(winner_ref_id, conn=conn)
        if not policy_for(winner_type).disputes_counterparty:
            return f"a {winner_type} hub cannot dispute another claim"
    if relation == EXPLAINS_RELATION:
        merged = (loser_ref_id, winner_ref_id)
        if outbound:
            cycle = any(
                other_ref_id in store.ancestors(relation, m, conn=conn) for m in merged
            )
        else:
            cycle = not store.ancestors(relation, other_ref_id, conn=conn).isdisjoint(
                merged
            )
        if cycle:
            return "it would close an explains cycle"
    return None


def _build_merge_plan(
    store: Store, conn: Any, *, loser_ref_id: int, winner_ref_id: int
) -> MergePlan:
    """Read-only: compute the full :class:`MergePlan` for collapsing
    ``loser_ref_id`` into ``winner_ref_id`` on ``conn``. Never writes.

    Raises :class:`BadInput` for structural/usage problems (a ref that
    doesn't exist at all, a live-but-not-a-claim-hub ref, a hypothesis hub
    on either side, or a
    soft-deleted loser with no recorded merge into this winner) — those
    are caller mistakes, not part of "the plan" a dry-run reports
    (requirement 8's plan is about the merge's own mechanics, e.g. the
    publish-state refusal, which IS reported rather than raised here).
    """
    loser_row = conn.execute(
        "SELECT retired_at FROM refs WHERE ref_id = %s", (loser_ref_id,)
    ).fetchone()
    if loser_row is None:
        raise BadInput(f"loser ref_id={loser_ref_id} does not exist")

    if loser_row[0] is not None:  # loser already soft-deleted
        if _collapse_recorded(
            conn, loser_ref_id=loser_ref_id, winner_ref_id=winner_ref_id
        ):
            return MergePlan(
                loser_ref_id=loser_ref_id,
                winner_ref_id=winner_ref_id,
                already_merged=True,
                can_merge=True,
                block_reason=None,
                edges=[],
            )
        raise BadInput(
            f"loser ref_id={loser_ref_id} is already deleted, but carries no "
            f"recorded {MERGE_COLLAPSE_RELATION!r} merge link into winner "
            f"ref_id={winner_ref_id} -- refusing to guess what deleted it",
            next=(
                "if this loser was merged into a DIFFERENT winner, that's not "
                "this merge's business; if it was deleted for an unrelated "
                "reason, taproot merge cannot restore/redirect it"
            ),
        )

    if not _is_claim_hub(loser_ref_id, conn=conn):
        raise BadInput(
            f"loser ref_id={loser_ref_id} is not a live TAPROOT:claim hub",
            next="merge only collapses one claim hub into another",
        )
    if not _is_claim_hub(winner_ref_id, conn=conn):
        raise BadInput(
            f"winner ref_id={winner_ref_id} is not a live TAPROOT:claim hub",
            next="merge only collapses one claim hub into another",
        )

    # A hypothesis carries motivation edges and no evidence; folding one
    # into a claim hub (or evidence into one) crosses the two. Raised
    # here, not reported on the plan, so the dry run and every caller
    # (CLI, claim page, MCP edit door) refuse alike (gr684893).
    hypotheses = [
        f"the {label} fi{ref_id}"
        for label, ref_id in (("loser", loser_ref_id), ("winner", winner_ref_id))
        if _is_hypothesis_hub(ref_id, conn=conn)
    ]
    if hypotheses:
        raise BadInput(
            f"cannot merge fi{loser_ref_id} into fi{winner_ref_id}: "
            f"{' and '.join(hypotheses)} "
            f"{'is a hypothesis hub' if len(hypotheses) == 1 else 'are hypothesis hubs'}"
            " - a hypothesis is promoted or withdrawn through its own door, "
            "never merged",
            next=(
                "get(kind='skill', id='precis-nanopub-help')  # 'Record a "
                "rejection' withdraws a hypothesis; a reviewer's approve on "
                "its claim page promotes it"
            ),
        )

    blocked: list[str] = []
    past_candidate: dict[str, bool] = {}
    for label, ref_id in (("loser", loser_ref_id), ("winner", winner_ref_id)):
        states = _publish_states_past_candidate(conn, ref_id)
        past_candidate[label] = bool(states)
        if states:
            blocked.append(
                f"{label} ref_id={ref_id} has nanopub_publish state(s) {states} "
                "(past 'candidate')"
            )
    # Live draft chunks citing the loser are re-pointed to the winner by
    # the apply step (gr265228), so retire_ref's cited-finding guard finds
    # nothing left to refuse.
    cite_rewrites = _plan_cite_rewrites(
        conn, loser_ref_id=loser_ref_id, winner_ref_id=winner_ref_id
    )

    # Enumerate EVERY live link touching the loser, in either direction,
    # regardless of relation -- the live vocabulary, not a hardcoded list
    # (requirement 1: evidence edges, cites from draft chunks, refines,
    # contradicts, conjunct-of, and anything a future relation adds).
    rows = conn.execute(
        "SELECT link_id, src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id, "
        "       relation, meta "
        "FROM links WHERE src_ref_id = %s OR dst_ref_id = %s",
        (loser_ref_id, loser_ref_id),
    ).fetchall()

    edges: list[MergeEdge] = []
    blocked_edges: list[MergeBlockedEdge] = []
    for (
        link_id,
        src_ref_id,
        src_chunk_id,
        dst_ref_id,
        dst_chunk_id,
        relation,
        meta,
    ) in rows:
        outbound = src_ref_id == loser_ref_id
        new_src = winner_ref_id if src_ref_id == loser_ref_id else src_ref_id
        new_dst = winner_ref_id if dst_ref_id == loser_ref_id else dst_ref_id
        other_ref_id = dst_ref_id if outbound else src_ref_id
        direction: Literal["outbound", "inbound"] = (
            "outbound" if outbound else "inbound"
        )
        edge_meta = dict(meta or {})

        if new_src == new_dst:
            # The loser was linked directly to the winner (or this row is
            # itself a stale collapse edge from a prior partial attempt) --
            # repointing would make the winner point at itself. Drop
            # (requirement 3), never insert a self-loop.
            edges.append(
                MergeEdge(
                    link_id=int(link_id),
                    relation=relation,
                    direction=direction,
                    other_ref_id=int(other_ref_id),
                    src_chunk_id=src_chunk_id,
                    dst_chunk_id=dst_chunk_id,
                    meta=edge_meta,
                    action="drop_self_loop",
                )
            )
            continue

        # Collision check (requirement 2): does the winner already hold
        # this exact edge? Full endpoint match -- src/dst ref AND chunk,
        # not just (src_ref, dst_ref, relation) -- so two chunk-grounded
        # cites from DIFFERENT loser chunks stay distinct (they are NOT
        # redundant: "the set of chunks that support this point").
        dup = conn.execute(
            "SELECT link_id FROM links "
            "WHERE src_ref_id = %s AND src_chunk_id IS NOT DISTINCT FROM %s "
            "AND dst_ref_id = %s AND dst_chunk_id IS NOT DISTINCT FROM %s "
            "AND relation = %s AND link_id != %s LIMIT 1",
            (new_src, src_chunk_id, new_dst, dst_chunk_id, relation, link_id),
        ).fetchone()

        if dup is not None:
            edges.append(
                MergeEdge(
                    link_id=int(link_id),
                    relation=relation,
                    direction=direction,
                    other_ref_id=int(other_ref_id),
                    src_chunk_id=src_chunk_id,
                    dst_chunk_id=dst_chunk_id,
                    meta=edge_meta,
                    action="drop_redundant",
                    duplicate_of_link_id=int(dup[0]),
                )
            )
        else:
            refusal = _repoint_refusal(
                store,
                conn,
                relation=relation,
                outbound=outbound,
                other_ref_id=int(other_ref_id),
                loser_ref_id=loser_ref_id,
                winner_ref_id=winner_ref_id,
            )
            if refusal is not None:
                blocked_edges.append(
                    MergeBlockedEdge(
                        link_id=int(link_id),
                        src_ref_id=int(src_ref_id),
                        dst_ref_id=int(dst_ref_id),
                        relation=relation,
                        reason=f"cannot move to fi{winner_ref_id}: {refusal}",
                    )
                )
            edges.append(
                MergeEdge(
                    link_id=int(link_id),
                    relation=relation,
                    direction=direction,
                    other_ref_id=int(other_ref_id),
                    src_chunk_id=src_chunk_id,
                    dst_chunk_id=dst_chunk_id,
                    meta=edge_meta,
                    action="repoint",
                )
            )

    return MergePlan(
        loser_ref_id=loser_ref_id,
        winner_ref_id=winner_ref_id,
        already_merged=False,
        can_merge=not blocked and not blocked_edges,
        block_reason="; ".join(blocked + [str(e) for e in blocked_edges]) or None,
        edges=edges,
        cite_rewrites=cite_rewrites,
        blocked_edges=blocked_edges,
        loser_past_candidate=past_candidate["loser"],
        winner_past_candidate=past_candidate["winner"],
    )


@trust_door("computed")
def _apply_merge_plan(
    store: Store,
    conn: Any,
    plan: MergePlan,
    *,
    set_by: ActorSlug,
) -> list[MergeCiteRewrite]:
    """Write side of :func:`merge_hubs`: apply an already-computed,
    already-allowed (``plan.can_merge``) :class:`MergePlan` on ``conn``.

    Re-uses the plan's own per-edge decisions rather than re-querying for
    collisions -- the read-then-decide-then-write split means every write
    here is a plain ``UPDATE``/``DELETE`` by ``link_id``, no risk of a
    duplicate decision changing between planning and applying within the
    same transaction.

    Returns the cite rewrites actually written (the applied subset of
    ``plan.cite_rewrites``), which :func:`merge_hubs` reports in place of
    the dry-run proposal.
    """
    for edge in plan.edges:
        if edge.action == "repoint":
            column = "src_ref_id" if edge.direction == "outbound" else "dst_ref_id"
            conn.execute(
                f"UPDATE links SET {column} = %s WHERE link_id = %s",
                (plan.winner_ref_id, edge.link_id),
            )
        else:  # drop_redundant | drop_self_loop -- links has no retired_at
            conn.execute("DELETE FROM links WHERE link_id = %s", (edge.link_id,))

    # Re-point live draft prose citing the loser BEFORE the retire below
    # (whose cited-finding guard would otherwise refuse).
    applied = apply_cite_rewrites(
        store,
        conn,
        plan.cite_rewrites,
        source={
            "tool": "taproot-merge",
            "merged": f"fi{plan.loser_ref_id}->fi{plan.winner_ref_id}",
        },
    )

    # Record the collapse BEFORE retiring the loser: link_claims requires
    # both endpoints to be live TAPROOT:claim hubs, which the loser still
    # is at this point in the transaction (requirement 6). Idempotent by
    # construction (link_claims no-ops on an existing edge) -- if the loser
    # already carried a refines->winner edge from a manual `taproot refine`
    # done before the merge, the loop above already dropped it as a
    # self-loop (loser->winner, repointed src loser->winner == dst winner),
    # so this always (re)creates exactly one collapse edge.
    link_claims(
        store,
        from_hub_ref_id=plan.loser_ref_id,
        to_hub_ref_id=plan.winner_ref_id,
        relation=MERGE_COLLAPSE_RELATION,
        set_by=set_by,
        conn=conn,
    )

    store.retire_ref(plan.loser_ref_id, conn=conn)
    return applied


def _require_actor(conn: Any, set_by: str) -> None:
    """Refuse an unknown ``set_by`` before any write, listing valid slugs
    (gr478510: the bare FK error gave no hint)."""
    if conn.execute("SELECT 1 FROM actors WHERE slug = %s", (set_by,)).fetchone():
        return
    slugs = [r[0] for r in conn.execute("SELECT slug FROM actors ORDER BY slug")]
    raise BadInput(
        f"set_by actor {set_by!r} does not exist (valid actors: "
        f"{', '.join(slugs)}; see the actors table)",
        next="pass --set-by <one of the valid actors>",
    )


def supersede_call(duplicate: str, survivor: str) -> str:
    """The agent call that retires the hub ``duplicate`` and records
    ``survivor`` as its successor -- the only route for a pair a merge
    refuses."""
    return (
        f"delete(kind='finding', id='{duplicate}', superseded_by='{survivor}', "
        "reason='<why they are the same claim>')"
    )


#: The ``delete(kind='finding', args={...})`` key that opts into the hub
#: retirement procedure for a hub past ``'candidate'`` (gr760607).
RETIRE_PUBLISHED_ARG = "retire_published"


def retire_published_call(hub: str, successor: str | None, reason: str) -> str:
    """The agent call of the hub retirement procedure: retire the hub past
    ``'candidate'`` named ``hub``, superseded by ``successor`` (or retracted
    when ``None``), with the publish record kept (gr760607)."""
    sup = f"superseded_by='{successor}', " if successor else ""
    return (
        f"delete(kind='finding', id='{hub}', {sup}reason='{reason}', "
        f"args={{'{RETIRE_PUBLISHED_ARG}': True}})"
    )


def supersede_advice(plan: MergePlan) -> str:
    """What to do instead of a merge the publish-state block refuses. A
    supersede retires the duplicate, so the hub past ``'candidate'`` is
    always the survivor, whichever of loser/winner the caller named; with
    both past ``'candidate'`` the named loser retires through the hub
    retirement procedure instead (gr760607)."""
    lo, wi = f"fi{plan.loser_ref_id}", f"fi{plan.winner_ref_id}"
    if plan.loser_past_candidate and plan.winner_past_candidate:
        return (
            f"{lo} and {wi} are both past 'candidate', so neither can be merged "
            "and the plain delete door refuses both. Retire the duplicate "
            "through the retirement procedure, which keeps its publish record "
            "as 'superseded' and files the owner todo for any signed or "
            "published artifact: "
            f"{retire_published_call(lo, wi, '<why they are the same claim>')}"
        )
    keep, dup = (lo, wi) if plan.loser_past_candidate else (wi, lo)
    return (
        f"Supersede the duplicate {dup} (still at 'candidate') by {keep} (past "
        f"'candidate', always the one kept): {supersede_call(dup, keep)}"
    )


def merge_past_candidate_next(plan: MergePlan) -> str:
    """The ``next=`` for the publish-state block: no actor may merge a hub
    past ``'candidate'`` (gr754451), so it says what to do instead."""
    return (
        "no merge is possible once either hub is past 'candidate' (frozen "
        "identity: a merge would re-identify a reviewed/signed/published "
        f"artifact), by the agent door or the operator CLI. {supersede_advice(plan)}"
    )


def merge_hubs(
    store: Store,
    *,
    loser_ref_id: int,
    winner_ref_id: int,
    set_by: ActorSlug = "agent",
    dry_run: bool = False,
    conn: Any = None,
) -> MergePlan:
    """Collapse ``loser_ref_id`` into ``winner_ref_id`` -- the merge door
    (the merge door, shipped 2026-08-20) neither :func:`apply_placement`
    nor :func:`refine_claim_sentence`/:func:`link_claims` provide (both
    only dedup/link, never absorb one existing hub into another).

    One transaction (``dry_run=False``): repoint/dedup/drop-self-loop every
    live ``links`` row on the loser (:func:`_build_merge_plan`), record the
    collapse via ``loser --{MERGE_COLLAPSE_RELATION}--> winner``
    (:func:`link_claims`), soft-delete the loser. The winner's
    ``title``/``scope``/``pub_id`` are never touched. ``links`` has no
    ``retired_at``, so every drop is a **hard** DELETE -- ``dry_run=True``
    runs the identical plan and returns it without ever opening a write.

    Live draft chunks citing ``[fi<loser>]`` are rewritten to cite the
    winner in the same transaction (:class:`MergeCiteRewrite`, listed in
    ``plan.cite_rewrites``; gr265228), including cite lists. Duplicate winner
    cites collapse within each run of adjacent citation groups, including
    pre-existing duplicates. Blank lines and hard line breaks end a run. A chunk edited since
    the plan read it fails the merge rather than being overwritten.

    **Refusal**: either side past ``'candidate'`` in ``nanopub_publish``,
    or a loser edge :func:`link_claims` would refuse on the winner
    (``plan.blocked_edges``: a ``disputes`` edge the winner's claim type
    forbids, an ``explains`` edge that would close a cycle), blocks the
    merge (visible in a dry run's ``plan.can_merge``; a real run raises
    :class:`BadInput`). **Idempotent**: an already-soft-deleted
    loser with the collapse-record edge already in place short-circuits to
    ``plan.already_merged=True``; one without it is a caller mistake and
    raises. **Known gap**: the loser's own ``'candidate'``-state
    ``nanopub_publish`` rows aren't migrated onto the winner.

    Returns the :class:`MergePlan` (same shape for dry vs real run).

    Raises:
        BadInput: same ``ref_id`` on both sides; a nonexistent or non-hub
            ref; a hypothesis hub on either side (dry run too); a soft-deleted
            loser with no recorded merge into this winner; or (real run)
            either side past ``candidate``, a blocked edge, or a cited
            draft chunk that changed since the plan read it.
    """
    if loser_ref_id == winner_ref_id:
        raise BadInput(
            f"cannot merge a hub into itself (ref_id={loser_ref_id})",
            next="loser and winner must be two distinct claim hubs",
        )

    def _do(c: Any) -> MergePlan:
        _require_actor(c, set_by)
        if not dry_run:
            # Take the retirement lock before rewriting drafts. A repair
            # may be holding this hub FOR SHARE as its live successor.
            c.execute(
                "SELECT 1 FROM refs WHERE ref_id = %s FOR NO KEY UPDATE",
                (loser_ref_id,),
            )
        plan = _build_merge_plan(
            store, c, loser_ref_id=loser_ref_id, winner_ref_id=winner_ref_id
        )
        if dry_run or plan.already_merged:
            return plan
        if not plan.can_merge:
            raise BadInput(
                f"cannot merge fi{loser_ref_id} into fi{winner_ref_id}: "
                f"{plan.block_reason}",
                next=(
                    "remove the blocked edge(s), then retry: "
                    + "; ".join(e.remove_call for e in plan.blocked_edges)
                    if plan.blocked_by_edges_only
                    else merge_past_candidate_next(plan)
                ),
            )
        applied = _apply_merge_plan(store, c, plan, set_by=set_by)
        log.info(
            "taproot: merged hub ref_id=%s into ref_id=%s (%d edge(s) "
            "repointed, %d dropped)",
            loser_ref_id,
            winner_ref_id,
            sum(1 for e in plan.edges if e.action == "repoint"),
            sum(1 for e in plan.edges if e.action != "repoint"),
        )
        # A real run reports what it wrote, not the dry-run proposal.
        return replace(plan, cite_rewrites=applied)

    if conn is not None:
        return _do(conn)
    if dry_run:
        # Read-only planning never needs a write transaction.
        with store.pool.connection() as c:
            return _do(c)
    with store.tx() as c:
        return _do(c)


def _mint_for_placement(
    store: Store,
    claim: CanonicalClaim,
    placement: Placement,
    *,
    paper_ref_id: int | None,
    role: str,
    meta: dict[str, Any] | None,
    set_by: ActorSlug,
    conn: Any,
    pending_checks: list[int] | None,
    attach_paper: bool,
    extra_meta: dict[str, Any] | None = None,
) -> int:
    """Shared ``new``/``new_contradicts`` mint-or-converge, for both
    :func:`apply_placement` (atoms, ``attach_paper=True``) and
    :func:`apply_extraction`'s composite handling (``attach_paper=False`` —
    a composite never gets a direct evidence edge, step 3). One mint-logic
    path rather than a fork: :func:`mint_hub` (+ the hub<->hub ``disputes``
    link for ``new_contradicts``), optionally followed by
    :func:`attach_evidence`.

    ``extra_meta`` passes through to :func:`mint_hub` — the not-a-claim
    memo (step 8) for a freshly-minted composite.
    """
    owned_checks: list[int] = []
    sink = pending_checks if conn is not None else owned_checks

    def _do(c: Any) -> int:
        claim_hub = mint_hub(store, claim, set_by=set_by, conn=c, extra_meta=extra_meta)
        if attach_paper:
            if paper_ref_id is None:  # pragma: no cover — defensive
                raise BadInput("attach_paper=True requires a paper_ref_id")
            attach_evidence(
                store,
                hub_ref_id=claim_hub,
                paper_ref_id=paper_ref_id,
                role=role,
                meta=meta,
                set_by=set_by,
                conn=c,
                pending_checks=sink,
            )
        if placement.action == "new_contradicts":
            if placement.contradicts_hub_ref_id is None:
                raise BadInput(
                    "new_contradicts placement has no contradicts_hub_ref_id"
                )
            # Hub <-> hub: the judge's verdict files a non-blocking
            # `disputes` open question, never the adjudication-only
            # `contradicts` (docs/backlog/disputes-edge-nonblocking-
            # disagreement.md D3) — an unreviewed MEDIUM-tier LLM call is
            # never itself the warrant for blocking publication. Skipped
            # when either side's type is not a disputes counterparty
            # (claim_type.py: a landscape sentence states the common case
            # and neither contradicts nor is contradicted by one result).
            types = (
                _hub_claim_type(claim_hub, conn=c),
                _hub_claim_type(placement.contradicts_hub_ref_id, conn=c),
            )
            if all(policy_for(t).disputes_counterparty for t in types):
                store.add_link(
                    src_ref_id=claim_hub,
                    dst_ref_id=placement.contradicts_hub_ref_id,
                    relation=validate_relation("disputes", store=store),
                    set_by=set_by,
                    conn=c,
                )
            else:
                log.info(
                    "taproot: placement disputes %s -> %s skipped (types %s)",
                    claim_hub,
                    placement.contradicts_hub_ref_id,
                    types,
                )
        return claim_hub

    if conn is not None:
        return _do(conn)
    with store.tx() as c:
        hub_id = _do(c)
    if attach_paper:
        # Transaction committed — now it is safe to reach the network.
        run_retraction_checks(store, owned_checks, hub_ref_id=hub_id)
    return hub_id


def apply_placement(
    store: Store,
    claim: CanonicalClaim,
    placement: Placement,
    *,
    paper_ref_id: int,
    role: str = _DEFAULT_ROLE,
    meta: dict[str, Any] | None = None,
    todo_fn: Callable[[CanonicalClaim, Placement], Any] | None = None,
    set_by: ActorSlug = "agent",
    conn: Any = None,
    pending_checks: list[int] | None = None,
) -> int | None:
    """Persist a canonicalizer :class:`Placement` through the write door.

    Routing (mirrors :func:`precis.taproot.canon.place`):

    * ``attach`` — attach this paper as evidence on the matched hub.
    * ``new`` — mint a hub, attach the paper.
    * ``new_contradicts`` — mint a hub, attach the paper, and link the new hub
      ``disputes`` the existing (opposite-*claim*) hub — a non-blocking open
      question, not an adjudicated verdict (``contradicts`` is Part 2 only).
    * ``needs_review`` — file a ``kind='todo'`` via ``todo_fn`` and attach
      **nothing** (open #16: a risky merge is never auto-applied).

    **Composite downgrade**: an ``attach`` placement whose hub is a
    **composite** (:func:`_is_composite_hub`) downgrades to ``needs_review``
    instead of attaching — evidence must never land on a composite
    (:func:`attach_evidence`'s own guard would raise), and letting that
    raise inside a caller's savepoint would drop the evidence with only a
    log line instead of filing a todo a human can act on.

    Returns the hub ref_id attached to/minted, or ``None`` for
    ``needs_review`` (including the composite downgrade). ``role`` is the
    evidence role for the paper edge; originator promotion is derived
    later.

    ``conn`` (Phase 3 W1) lets a caller with an already-open transaction
    (chase's per-finding ``conn``) fold the mint + attach into it. ``None``
    (default): ``attach`` writes standalone via :func:`attach_evidence`'s
    own ``store.tx()``; ``new``/``new_contradicts`` open one shared
    ``store.tx()`` for the mint + attach (+ disputes link). Exception:
    ``needs_review`` never passes ``conn`` to ``todo_fn`` — filing the
    review todo is an intentionally separate, self-committing side-effect.
    """
    action = placement.action

    def _file_needs_review() -> None:
        if todo_fn is not None:
            todo_fn(claim, placement)
        else:
            log.warning(
                "taproot: needs_review placement dropped (no todo_fn): %s",
                placement.reason,
            )

    if action == "attach":
        hub_ref_id = placement.hub_ref_id
        if hub_ref_id is None:
            raise BadInput("attach placement has no hub_ref_id")

        if conn is not None:
            is_composite = _is_composite_hub(hub_ref_id, conn=conn)
        else:
            with store.pool.connection() as c:
                is_composite = _is_composite_hub(hub_ref_id, conn=c)
        if is_composite:
            log.info(
                "taproot: attach placement on composite hub_ref_id=%s downgraded "
                "to needs_review (evidence attaches to atom hubs only)",
                hub_ref_id,
            )
            _file_needs_review()
            return None

        # conn=None here means attach_evidence owns (and commits) its own
        # transaction, so it runs the check itself and the sink stays empty.
        attach_evidence(
            store,
            hub_ref_id=hub_ref_id,
            paper_ref_id=paper_ref_id,
            role=role,
            meta=meta,
            set_by=set_by,
            conn=conn,
            pending_checks=pending_checks if conn is not None else [],
        )
        return hub_ref_id

    if action in ("new", "new_contradicts"):
        return _mint_for_placement(
            store,
            claim,
            placement,
            paper_ref_id=paper_ref_id,
            role=role,
            meta=meta,
            set_by=set_by,
            conn=conn,
            pending_checks=pending_checks,
            attach_paper=True,
        )

    if action == "needs_review":
        _file_needs_review()
        return None

    raise BadInput(f"unknown placement action: {action!r}")


def _not_claims_memo(not_claims: tuple[NotClaim, ...]) -> dict[str, dict[str, Any]]:
    """Build the sha-keyed memo dict step 8 stores on the composite hub —
    ``{claim_sha(text): {"text", "reason", "at"}}``. ``{}`` for an empty
    ``not_claims`` (the caller should treat that as "nothing to write")."""
    now = datetime.now(UTC).isoformat()
    return {
        claim_sha(nc["text"]): {"text": nc["text"], "reason": nc["reason"], "at": now}
        for nc in not_claims
    }


def _merge_not_claims_memo(
    store: Store, hub_ref_id: int, memo: dict[str, dict[str, Any]], *, conn: Any
) -> None:
    """Merge ``memo`` into an existing composite hub's
    ``meta[_NOT_CLAIMS_META_KEY]``, existing keys winning — the
    ``attach`` counterpart to :func:`mint_hub`'s ``extra_meta`` (a fresh
    hub has no existing entries to protect, so that path just writes).
    A re-extraction of the same rejected fragment computes the same
    ``claim_sha`` and finds its entry already present; nothing is
    overwritten or duplicated."""

    def _do(c: Any) -> None:
        row = c.execute(
            "SELECT meta FROM refs WHERE ref_id = %s AND retired_at IS NULL",
            (hub_ref_id,),
        ).fetchone()
        current = dict(row[0] or {}) if row is not None else {}
        existing_memo = dict(current.get(_NOT_CLAIMS_META_KEY) or {})
        merged = {**memo, **existing_memo}  # existing keys win
        store.update_ref(hub_ref_id, meta_patch={_NOT_CLAIMS_META_KEY: merged}, conn=c)

    if conn is not None:
        _do(conn)
    else:
        with store.tx() as c:
            _do(c)


def _apply_composite_placement(
    store: Store,
    claim: CanonicalClaim,
    placement: Placement,
    *,
    not_claims: tuple[NotClaim, ...],
    todo_fn: Callable[[CanonicalClaim, Placement], Any] | None,
    set_by: ActorSlug,
    conn: Any,
    composite_source: str | None = None,
) -> int | None:
    """Mint-or-converge the composite hub for one :func:`extract_claim`
    result, **without** any evidence edge (step 3: composites hold no
    direct evidence). ``attach`` resolves the existing hub id and merges
    the not-a-claim memo non-destructively; ``new``/``new_contradicts``
    mint via :func:`_mint_for_placement` (``attach_paper=False``) with the
    memo and ``meta.composite_source`` (``"model"``/``"coerced"``) seeded at
    insert time — an ``attach`` stores no new sentence, so it marks nothing;
    ``needs_review`` files the todo and mints
    nothing (no hub -> no memo target)."""
    action = placement.action
    memo = _not_claims_memo(not_claims) if not_claims else None

    if action == "attach":
        hub_ref_id = placement.hub_ref_id
        if hub_ref_id is None:
            raise BadInput("attach placement has no hub_ref_id")
        if memo:
            _merge_not_claims_memo(store, hub_ref_id, memo, conn=conn)
        return hub_ref_id

    if action in ("new", "new_contradicts"):
        extra_meta: dict[str, Any] = {}
        if memo:
            extra_meta[_NOT_CLAIMS_META_KEY] = memo
        if composite_source:
            extra_meta[_COMPOSITE_SOURCE_META_KEY] = composite_source
        return _mint_for_placement(
            store,
            claim,
            placement,
            paper_ref_id=None,
            role=_DEFAULT_ROLE,
            meta=None,
            set_by=set_by,
            conn=conn,
            pending_checks=None,
            attach_paper=False,
            extra_meta=extra_meta or None,
        )

    if action == "needs_review":
        if todo_fn is not None:
            todo_fn(claim, placement)
        else:
            log.warning(
                "taproot: composite needs_review placement dropped (no todo_fn): %s",
                placement.reason,
            )
        return None

    raise BadInput(f"unknown placement action: {action!r}")


@dataclass(frozen=True)
class ExtractionOutcome:
    """The hub ids :func:`apply_extraction` wrote — ``atom_hub_ids`` in
    the same order as the ``atoms`` list passed in (a ``needs_review``
    atom contributes no id), and ``composite_hub_id`` (``None`` when there
    was no composite, or the composite placement itself was
    ``needs_review``)."""

    atom_hub_ids: list[int]
    composite_hub_id: int | None
    #: ``explains`` edges written (new rows) / pairs skipped as unwritable
    #: (see :func:`apply_extraction` step 4) on this call. An idempotent
    #: re-run counts an already-present edge as neither.
    explains_written: int = 0
    explains_skipped: int = 0
    #: Atom index (position in the ``atoms`` arg) -> the hub ref_id it
    #: landed on, for callers that scope per-atom follow-up writes (e.g.
    #: corroborating evidence edges) to the atoms that actually placed —
    #: a ``needs_review`` atom simply has no entry, so index alignment is
    #: never lost to a skipped middle atom.
    atom_hub_index: dict[int, int] = field(default_factory=dict)


def apply_extraction(
    store: Store,
    *,
    atoms: list[tuple[CanonicalClaim, Placement]],
    composite: tuple[CanonicalClaim, Placement] | None,
    not_claims: tuple[NotClaim, ...] = (),
    explains: tuple[tuple[int, int], ...] = (),
    origin: str | None = None,
    paper_ref_id: int,
    role: str = _DEFAULT_ROLE,
    meta: dict[str, Any] | None = None,
    todo_fn: Callable[[CanonicalClaim, Placement], Any] | None = None,
    set_by: ActorSlug = "agent",
    conn: Any = None,
    pending_checks: list[int] | None = None,
    composite_source: str | None = None,
    atom_papers: list[tuple[int, dict[str, Any] | None] | None] | None = None,
) -> ExtractionOutcome:
    """Persist a full :class:`~precis.taproot.canon.ClaimExtraction` through
    the write door — the decomposition-aware orchestrator on top of
    :func:`apply_placement` (docs/backlog/taproot-atomic-claims.md step 2).
    Canon (LLM/ANN) stays out of this module: writes only, over
    already-judged ``(claim, placement)`` pairs.

    1. Each ``atoms`` pair -> :func:`apply_placement` as for a single claim
       (``needs_review`` contributes no id to
       :attr:`ExtractionOutcome.atom_hub_ids`).
    2. ``composite`` (if given) -> mint-or-converge with **no** evidence edge
       via :func:`_apply_composite_placement`, which also writes/merges the
       ``not_claims`` audit memo onto the composite hub, and stamps a newly
       minted composite hub's ``meta.composite_source`` (``composite_source``
       arg: ``"model"``/``"coerced"``, from ``ClaimExtraction``).
    3. Every placed atom hub gets ``link_claims(atom, composite,
       relation="conjunct-of")``.
    4. Each ``explains`` pair ``(explaining index, explained index)`` — 0-based
       positions in ``atoms`` — whose two atoms both landed on a hub gets
       ``link_claims(explaining, explained, relation="explains")``. A pair
       that cannot be written is skipped, never raised: an out-of-range or
       self index, a ``needs_review`` endpoint (no hub id), two atoms that
       converged on the SAME hub, or an edge that would close a cycle. The
       migration gate (``classify_extraction`` → ``bad-explains``) is what
       holds a malformed extraction; this door only refuses to write a
       wrong edge. The edge is written whether or not there is a composite.
       Every skipped pair logs a WARNING naming ``origin`` (the caller's
       source span, e.g. ``"dc123"``) and is counted in
       :attr:`ExtractionOutcome.explains_skipped`.

    ``atom_papers`` (optional, aligned with ``atoms``) overrides the
    default ``(paper_ref_id, meta)`` evidence write per atom — entry
    ``(paper_ref_id, meta)`` for that atom's primary edge, or ``None`` to
    keep the default. The draft-backfill harvest uses it to give each
    verified split atom the edge of the supporter whose own passage
    asserted it, rather than the run's first supporter uniformly. A
    length mismatch refuses at the door (:class:`BadInput`).

    Idempotency falls out of the primitives: :func:`mint_hub`'s pub_id
    converges re-runs, :func:`link_claims` no-ops on an existing edge, and
    :func:`_merge_not_claims_memo` is sha-keyed and existing-wins.
    """
    if atom_papers is not None and len(atom_papers) != len(atoms):
        raise BadInput(
            f"atom_papers has {len(atom_papers)} entries for {len(atoms)} atoms",
            next="pass one (paper_ref_id, meta) entry (or None) per atom",
        )
    atom_hub_ids: list[int] = []
    hub_by_atom_index: dict[int, int] = {}
    for atom_index, (atom_claim, atom_placement) in enumerate(atoms):
        override = atom_papers[atom_index] if atom_papers is not None else None
        atom_paper_ref_id, atom_meta = (
            override if override is not None else (paper_ref_id, meta)
        )
        hub_id = apply_placement(
            store,
            atom_claim,
            atom_placement,
            paper_ref_id=atom_paper_ref_id,
            role=role,
            meta=atom_meta,
            todo_fn=todo_fn,
            set_by=set_by,
            conn=conn,
            pending_checks=pending_checks,
        )
        if hub_id is not None:
            atom_hub_ids.append(hub_id)
            hub_by_atom_index[atom_index] = hub_id

    composite_hub_id: int | None = None
    if composite is not None:
        composite_claim, composite_placement = composite
        composite_hub_id = _apply_composite_placement(
            store,
            composite_claim,
            composite_placement,
            not_claims=not_claims,
            todo_fn=todo_fn,
            set_by=set_by,
            conn=conn,
            composite_source=composite_source,
        )

    if composite_hub_id is not None:
        for atom_hub_id in atom_hub_ids:
            link_claims(
                store,
                from_hub_ref_id=atom_hub_id,
                to_hub_ref_id=composite_hub_id,
                relation="conjunct-of",
                set_by=set_by,
                conn=conn,
            )

    explains_written = 0
    explains_skipped = 0
    for explaining_index, explained_index in explains:
        explaining_hub = hub_by_atom_index.get(explaining_index)
        explained_hub = hub_by_atom_index.get(explained_index)
        if (
            explaining_hub is None
            or explained_hub is None
            or explaining_hub == explained_hub
        ):
            log.warning(
                "taproot: dropping explains pair (%s, %s) from %s: index out "
                "of range, endpoint not placed, or both atoms on the same hub",
                explaining_index,
                explained_index,
                origin or "unknown",
            )
            explains_skipped += 1
            continue
        try:
            wrote = link_claims(
                store,
                from_hub_ref_id=explaining_hub,
                to_hub_ref_id=explained_hub,
                relation=EXPLAINS_RELATION,
                set_by=set_by,
                conn=conn,
            )
        except BadInput as exc:  # e.g. would close a cycle
            log.warning(
                "taproot: dropping explains pair fi%s -> fi%s from %s: %s",
                explaining_hub,
                explained_hub,
                origin or "unknown",
                exc,
            )
            explains_skipped += 1
            continue
        explains_written += int(wrote)

    return ExtractionOutcome(
        atom_hub_ids=atom_hub_ids,
        composite_hub_id=composite_hub_id,
        explains_written=explains_written,
        explains_skipped=explains_skipped,
        atom_hub_index=hub_by_atom_index,
    )


__all__ = [
    "CLAIM_LINK_RELATIONS",
    "EVIDENCE_SRC_KINDS",
    "EXPLAINS_RELATION",
    "HUB_ROLES",
    "JUDGE_SETUP_CHARS",
    "MERGE_COLLAPSE_RELATION",
    "META_REGROUND_LOG",
    "META_REGROUND_SEEN",
    "META_REJECTED",
    "MOTIVATION_RELATION",
    "MOTIVATION_SRC_KINDS",
    "REGROUND_LOG_MAX",
    "EvidenceHandle",
    "ExtractionOutcome",
    "MergeBlockedEdge",
    "MergeEdge",
    "MergePlan",
    "TitleRoundTripError",
    "WouldStrandHub",
    "append_reground_log",
    "apply_extraction",
    "apply_placement",
    "attach_evidence",
    "attach_motivation",
    "cap_removed_meta",
    "human_rejected",
    "judgement_fields",
    "link_claims",
    "live_evidence_count",
    "live_evidence_handles",
    "merge_hubs",
    "mint_hub",
    "reattach_as_disputes",
    "refine_claim_sentence",
    "reground_counts",
    "reground_log_entry",
    "remove_disputes",
    "remove_evidence",
]
