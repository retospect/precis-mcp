"""A plugin job type declares its factory-console row on its ``JobTypeSpec``.

The pcb package's ``pcb_argue`` / ``pcb_review`` jobs spend model budget, so
their rows carry ``uses_model`` and ``cost_sources``; the registry merges
them into ``SERVICES`` and ``SERVICES_BY_NAME`` the way the in-tree rows sit.
"""

from __future__ import annotations

import logging

import pytest

from precis.workers.job_types import JobTypeSpec
from precis.workers.registry import (
    SERVICES_BY_NAME,
    ServiceKind,
    ServiceSpec,
    plugin_service_rows,
)


def _job(name: str, service: object | None) -> JobTypeSpec:
    return JobTypeSpec(
        name=name,
        params_schema={"type": "object"},
        compatible_executors=frozenset({"job_inproc"}),
        requires=frozenset(),
        description="stand-in",
        run=lambda *a, **k: None,
        service=service,
    )


def _row(name: str, kind: ServiceKind = ServiceKind.JOB) -> ServiceSpec:
    return ServiceSpec(
        name=name,
        label="Stand-in review (job)",
        category="jobs",
        kind=kind,
        uses_model=True,
        cost_sources=("stand-in-review",),
        doc_skill="precis-overview",
    )


def test_a_plugin_job_type_row_is_returned_with_its_cost_sources() -> None:
    row = _row("standin_review")
    (got,) = plugin_service_rows({"standin_review": _job("standin_review", row)}, {})
    assert got is row
    assert got.uses_model and got.cost_sources == ("stand-in-review",)


def test_a_job_type_without_a_row_adds_nothing() -> None:
    assert plugin_service_rows({"a": _job("a", None)}, {}) == ()


@pytest.mark.parametrize(
    "name,row",
    [
        ("a", _row("other")),  # name differs from the job type
        ("b", _row("b", ServiceKind.PASS)),  # not a JOB row
        ("c", "not a ServiceSpec"),
        ("paper_pull", _row("paper_pull")),  # a built-in row holds the name
    ],
)
def test_a_wrong_row_is_skipped_with_a_warning(
    name: str, row: object, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        out = plugin_service_rows({name: _job(name, row)}, SERVICES_BY_NAME)
    assert out == ()
    assert any(name in r.message for r in caplog.records)


def test_merging_the_same_row_twice_is_silent(caplog: pytest.LogCaptureFixture) -> None:
    row = _row("standin_review")
    specs = {"standin_review": _job("standin_review", row)}
    held = {"standin_review": row}  # the first merge already added it
    with caplog.at_level(logging.WARNING):
        assert plugin_service_rows(specs, held) == ()
    assert not caplog.records


def test_a_different_row_under_a_held_name_still_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    held = {"standin_review": _row("standin_review")}
    specs = {"standin_review": _job("standin_review", _row("standin_review"))}
    with caplog.at_level(logging.WARNING):
        assert plugin_service_rows(specs, held) == ()
    assert any("already has the name" in r.message for r in caplog.records)


def test_a_failed_plugin_load_is_retried_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.workers import job_types

    spec = _job("standin_job", _row("standin_job"))
    calls = {"n": 0}

    class _Ep:
        name = "standin_job"

        def load(self) -> JobTypeSpec:
            calls["n"] += 1
            if calls["n"] == 1:
                raise ImportError(
                    "cannot import name 'x' from partially initialized module"
                )
            return spec

    monkeypatch.setattr(job_types, "_entry_points", lambda group: [_Ep()])
    job_types._reset_plugin_cache()
    try:
        assert job_types._get_plugin_specs() == {}
        assert job_types._plugin_discovery_final() is False
        assert job_types._get_plugin_specs() == {"standin_job": spec}
        assert job_types._plugin_discovery_final() is True
    finally:
        job_types._reset_plugin_cache()
