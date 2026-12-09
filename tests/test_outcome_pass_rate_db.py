"""The pass-rate histogram on a real database (gr8888086): every outcome
in :data:`precis.plans.outcome.OUTCOMES` lands in its bucket, ``deny``
included, so the query and the vocabulary cannot drift apart."""

from __future__ import annotations

import uuid

import psycopg
import pytest

from precis.plans import outcome
from precis.store import Store
from tests.conftest import _active_dsn

pytestmark = pytest.mark.db


def test_every_outcome_lands_in_its_bucket(store: Store) -> None:
    kind = f"test.histogram-{uuid.uuid4().hex[:8]}"
    for value in outcome.OUTCOMES:
        store.insert_ref(
            kind="job",
            slug=None,
            title=f"run {value}",
            meta={
                "job_type": "run_slice",
                "task_kind": kind,
                "outcome": {"outcome": value, "gate_pass": value == "completed"},
            },
        )
    with psycopg.connect(_active_dsn()) as conn:
        [row] = [r for r in outcome.pass_rate_table(conn) if r["task_kind"] == kind]
    assert row["n"] == len(outcome.OUTCOMES)
    assert row["gate_passed"] == 1
    expected = dict.fromkeys(outcome.HISTOGRAM_COLUMNS, 0)
    for value in outcome.OUTCOMES:
        expected[outcome.HISTOGRAM_BUCKET[value]] += 1
    assert {c: row[c] for c in outcome.HISTOGRAM_COLUMNS} == expected
    assert row["deny"] == 1
