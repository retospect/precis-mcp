"""The dedup cost cutoff, asserted once over every pairwise-judge caller.

:func:`precis.taproot.canon.judge_candidate`'s ``DEDUP_MAX_DISTANCE`` cutoff
is the cheap dedup path gr698985 routes ``claim.dedup`` onto: under the
``embedding`` decide mode (the ``claim.dedup`` default) a *measured* ANN
distance past the cutoff is a ``"different"`` verdict with no LLM call,
while an *unmeasured* candidate (``measured=False`` — a same-passage or
lexical-recall sibling whose ``distance`` is a placeholder) always reaches
the judge. This module feeds the same three-candidate table through every
caller that can reach the pairwise judge, so a caller drifting back to the
legacy always-judged path fails one test, not seven:

* the agent mint door — ``put_hub``
* the backfill cascade — ``plan_chunk`` → ``_run_cascade._place_one``
* the campaign lexical recall — ``plan_chunk(campaign=…)``; the campaign
  row itself arrives ``measured=False`` at ``distance=inf``, so it must
  reach the judge too
* the chase worker's taproot bridge — ``_taproot_bridge``
* the directed mint — ``directed_mint``
* the migration apply cascade — ``apply_migrate._run_cascade``
* the nanopub "nearest claims" panel — ``nanopub_render._nearest_claims``
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from precis.dispatch import Hub
from precis.handlers import _finding_hub_mint
from precis.handlers.draft import DraftHandler
from precis.store.store import Store
from precis.store.types import Tag
from precis.taproot import apply_migrate
from precis.taproot.authoring import seed_claim_hub
from precis.taproot.backfill import plan_chunk
from precis.taproot.canon import (
    CanonicalClaim,
    ContainmentVerdict,
    MergeCandidate,
    Verdict,
)
from precis.taproot.directed import directed_mint
from precis.workers import chase
from precis_web import nanopub_render
from tests.test_taproot_backfill import (
    _extract_const,
    _pc_of,
    _qualify_echo,
    _seed_draft_para,
    _verify_all,
)
from tests.workers._helpers import seed_chunk, seed_ref

_QUERY = "Semiconducting ribbons remain stable at ambient temperature."
_SPAN = "Semiconducting ribbons remain stable at ambient temperature"
_NEAR = "A nearby measured claim phrased differently."
_FAR = "A distant measured claim about another topic entirely."
_UNMEASURED = "A placeholder claim no ANN query measured."

#: The three rows every caller sees: measured under the cutoff (0.35),
#: measured over it, and a placeholder ``distance`` never read as distant.
_NEAR_ID, _FAR_ID, _UNMEASURED_ID = 101, 102, 103


def _table() -> list[MergeCandidate]:
    return [
        MergeCandidate(hub_ref_id=_NEAR_ID, claim=_NEAR, distance=0.10),
        MergeCandidate(hub_ref_id=_FAR_ID, claim=_FAR, distance=0.60),
        MergeCandidate(
            hub_ref_id=_UNMEASURED_ID,
            claim=_UNMEASURED,
            distance=float("inf"),
            measured=False,
        ),
    ]


def _spy(seen: list[str]) -> Callable[[str, str], Verdict]:
    def _judge(a: str, b: str) -> Verdict:
        seen.append(b)
        return Verdict(verdict="different", confidence=0.9, rationale="test")

    return _judge


def _never(*_a: Any, **_k: Any) -> Any:
    raise AssertionError("should not be called")


def _block_table(*_a: Any, **_k: Any) -> list[MergeCandidate]:
    return _table()


def _claim(sentence: str) -> CanonicalClaim:
    return CanonicalClaim(sentence=sentence, scope={})


#: Drivers feed the table through one caller's real judge path and return
#: the claim texts the judge must have seen — the near + unmeasured rows by
#: default (never the far measured one); the campaign driver adds its
#: lexically-recalled hub.
def _mint_door(
    store: Store, hub: Hub, mp: pytest.MonkeyPatch, seen: list[str]
) -> set[str]:
    paper = seed_ref(store, title="mint paper", kind="paper")
    _finding_hub_mint.put_hub(
        store,
        sentence=_QUERY,
        scope={},
        supporters=[{"paper": paper}],
        embedder=object(),
        block_fn=_block_table,
        judge_fn=_spy(seen),
        merge_confirm_fn=_never,
        containment_fn=lambda *a: ContainmentVerdict(
            verdict="different", confidence=1.0, rationale="test"
        ),
    )
    return {_NEAR, _UNMEASURED}


def _backfill_cascade(
    store: Store, hub: Hub, mp: pytest.MonkeyPatch, seen: list[str]
) -> set[str]:
    draft = DraftHandler(hub=hub)
    _paper, pc = _pc_of(store)
    dc = _seed_draft_para(draft, hub, f"{_SPAN} [{pc}].")
    plan_chunk(
        store,
        embedder=None,
        chunk_id=dc,
        extract_fn=_extract_const(_QUERY),
        block_fn=_block_table,
        judge_fn=_spy(seen),
        merge_confirm_fn=_never,
        verify_batch_fn=_verify_all,
        qualify_fn=_qualify_echo,
    )
    return {_NEAR, _UNMEASURED}


def _campaign_recall(
    store: Store, hub: Hub, mp: pytest.MonkeyPatch, seen: list[str]
) -> set[str]:
    paper = seed_ref(store, title="campaign paper", kind="paper")
    camp = seed_claim_hub(
        store, sentence=_QUERY, scope={}, supporters=[{"paper": paper}]
    )
    store.add_tag(
        int(camp["hub_ref_id"]), Tag.open("campaign:tbl-camp"), set_by="system"
    )
    draft = DraftHandler(hub=hub)
    _paper2, pc = _pc_of(store, paper_title="cited paper")
    dc = _seed_draft_para(draft, hub, f"{_SPAN} [{pc}].")
    plan_chunk(
        store,
        embedder=None,
        chunk_id=dc,
        extract_fn=_extract_const(_QUERY),
        block_fn=_block_table,
        judge_fn=_spy(seen),
        merge_confirm_fn=_never,
        campaign="tbl-camp",
        verify_batch_fn=_verify_all,
        qualify_fn=_qualify_echo,
    )
    # The campaign hub's own row is distance=inf/measured=False — judged.
    return {_NEAR, _UNMEASURED, _QUERY}


def _chase_bridge(
    store: Store, hub: Hub, mp: pytest.MonkeyPatch, seen: list[str]
) -> set[str]:
    paper = seed_ref(store, title="terminal paper", kind="paper")
    seed_chunk(store, ref_id=paper, text="Terminal paper body prose.")
    finding_id = seed_ref(store, title=_QUERY, kind="finding")
    mp.setattr(chase, "block", _block_table)
    mp.setattr(chase, "dedup_judge", _spy(seen))
    mp.setattr(chase, "run_retraction_checks", lambda *a, **k: None)
    with store.pool.connection() as conn:
        chase._taproot_bridge(
            conn,
            store,
            chase.FindingRow(ref_id=finding_id, title=_QUERY, meta={}),
            chain=[{"ref_id": paper}],
            verification={"supports": "yes", "support_reason": "trace"},
            target={"slug": "terminal"},
            chunk_ord=0,
            embedder=object(),
        )
    return {_NEAR, _UNMEASURED}


def _directed(
    store: Store, hub: Hub, mp: pytest.MonkeyPatch, seen: list[str]
) -> set[str]:
    paper = seed_ref(store, title="source paper", kind="paper")
    chunk_id = seed_chunk(store, ref_id=paper, text="Source passage prose.")
    directed_mint(
        store,
        object(),
        proposed=_QUERY,
        chunk_id=chunk_id,
        qualify_fn=_qualify_echo,
        block_fn=_block_table,
        judge_fn=_spy(seen),
        merge_confirm_fn=_never,
    )
    return {_NEAR, _UNMEASURED}


def _apply_migrate(
    store: Store, hub: Hub, mp: pytest.MonkeyPatch, seen: list[str]
) -> set[str]:
    apply_migrate._run_cascade(
        _claim(_QUERY),
        store,
        object(),
        block_fn=_block_table,
        judge_fn=_spy(seen),
        merge_confirm_fn=_never,
    )
    return {_NEAR, _UNMEASURED}


def _nearest_panel(
    store: Store, hub: Hub, mp: pytest.MonkeyPatch, seen: list[str]
) -> set[str]:
    nanopub_render._nearest_claims(
        store,
        999,
        _QUERY,
        {},
        embedder=object(),
        nearest_fn=lambda *a, **k: _table(),
        judge_fn=_spy(seen),
        own_mergeable=True,
    )
    return {_NEAR, _UNMEASURED}


_DRIVERS: dict[str, Callable[[Store, Hub, pytest.MonkeyPatch, list[str]], set[str]]] = {
    "mint_door": _mint_door,
    "backfill_cascade": _backfill_cascade,
    "campaign_recall": _campaign_recall,
    "chase_bridge": _chase_bridge,
    "directed_mint": _directed,
    "apply_migrate": _apply_migrate,
    "nearest_panel": _nearest_panel,
}


@pytest.mark.parametrize("driver", sorted(_DRIVERS))
def test_every_pairwise_judge_caller_applies_the_embedding_cutoff(
    driver: str, store: Store, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same table, one row per caller: near measured → judged, far
    measured → ``"different"`` from the embedding with no ``judge_fn``
    call, unmeasured placeholder → judged."""
    seen: list[str] = []
    expected = _DRIVERS[driver](store, hub, monkeypatch, seen)

    assert set(seen) == expected
