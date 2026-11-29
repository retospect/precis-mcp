"""Paired live qualification eval. See tests/fixtures/taproot/README.md."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

import pytest

from precis.taproot.directed import qualify_claim
from precis.utils.llm.router import Tier

FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "src/precis/data/taproot/qualification_passages.jsonl"
)


@dataclass(frozen=True)
class QualificationCase:
    id: str
    passage: str
    proposed: str
    supported: bool
    rubric: str


def _load_cases() -> list[QualificationCase]:
    return [
        QualificationCase(**json.loads(line))
        for line in FIXTURE.read_text(encoding="utf-8").splitlines()
    ]


def test_qualification_fixture() -> None:
    cases = _load_cases()
    assert len({case.id for case in cases}) == len(cases)
    assert {case.supported for case in cases} == {True, False}
    assert all(
        case.id and case.proposed and case.rubric and 0 < len(case.passage) <= 3000
        for case in cases
    )


@pytest.mark.skipif(
    os.environ.get("PRECIS_TAPROOT_LIVE_EVAL") != "1",
    reason="live model costs; opt in with PRECIS_TAPROOT_LIVE_EVAL=1",
)
def test_qualification_compare_tiers() -> None:
    misses: dict[Tier, list[str]] = {Tier.BIG: [], Tier.SMALL: []}
    for case in _load_cases():
        print(f"\n{case.id}: expected supported={case.supported}. {case.rubric}")
        for tier in misses:
            result = qualify_claim(case.proposed, case.passage, tier=tier)
            if result.supported != case.supported:
                misses[tier].append(case.id)
            print(
                f"  {tier}: supported={result.supported}; "
                f"claim={result.claim!r}; quote={result.quote!r}; reason={result.reason}"
            )
    for tier, ids in misses.items():
        print(f"{tier} verdict mismatches ({len(ids)}): {', '.join(ids) or 'none'}")
    assert not misses[Tier.BIG]
