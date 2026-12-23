"""A larger memory requirement preserves the rest of the original request."""

from __future__ import annotations

from dataclasses import asdict, replace
from typing import Any

import pytest

from precis.testing import jobrun as fixtures
from precis.utils.container_limits import (
    container_cap_mb,
    container_limit_flags,
    job_estimate_mb,
)
from tests import test_unified_worker_admission as job_tests

job_store_connection = fixtures.job_store_connection
node = job_tests.node
STRUCTURED = asdict(replace(job_tests.CODE, mem_mb=2048))


def test_limit_reader_sees_structured_mib(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 2048 MiB request supplies both the estimate and the cap without modifying metadata."""
    monkeypatch.delenv("PRECIS_JOB_MEM_LIMIT", raising=False)
    meta = {"footprint_req": dict(STRUCTURED)}
    estimate = job_estimate_mb(meta)
    assert estimate == 2048.0
    assert container_cap_mb(container_limit_flags(mem_mb=estimate)) == 2048.0
    assert meta["footprint_req"] == STRUCTURED


@pytest.mark.parametrize("mem_mb", ["2048", True, 0, -1, float("nan"), None])
def test_limit_reader_refuses_unusable_structured_mib(mem_mb: Any) -> None:
    """The estimate is None for a string, boolean, non-positive, NaN, null, or absent memory value."""
    assert job_estimate_mb({"footprint_req": {**STRUCTURED, "mem_mb": mem_mb}}) is None
    assert (
        job_estimate_mb({"footprint_req": {"gpu": 1, "account": {"account:lane-a": 1}}})
        is None
    )
