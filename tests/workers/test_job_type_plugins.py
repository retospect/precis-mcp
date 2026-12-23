"""Plugin job_types are discovered via the ``precis.job_types``
entry-point group, checked for collisions, and dispatched
via their declared ``dispatch(ctx, spec)`` callable.

These tests run without a real wheel install — they patch the
``_entry_points`` indirection in
``precis.workers.job_types`` to inject fake EPs.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from precis.workers.job_types import (
    JOB_TYPE_PLUGIN_GROUP,
    JobTypeSpec,
    _reset_plugin_cache,
    get_job_type,
    known_job_types,
)


@pytest.fixture(autouse=True)
def _reset_cache_before_and_after() -> Any:
    """Plugin discovery is cached per-process. Tests inject fakes
    so we drop the cache around each test to keep them isolated."""
    _reset_plugin_cache()
    yield
    _reset_plugin_cache()


def _fake_ep(name: str, loader: Any) -> MagicMock:
    """Build a fake entry point matching ``importlib.metadata.EntryPoint``."""
    ep = MagicMock(spec=["name", "value", "load"])
    ep.name = name
    ep.value = "fake.module:thing"
    ep.load.return_value = loader
    return ep


def _patch_eps(monkeypatch: pytest.MonkeyPatch, eps: list[Any]) -> None:
    from precis.workers import job_types as jt

    def _stub(group: str) -> list[Any]:
        assert group == JOB_TYPE_PLUGIN_GROUP, f"unexpected group: {group!r}"
        return list(eps)

    monkeypatch.setattr(jt, "_entry_points", _stub)


class TestPluginDiscovery:
    """``_discover_job_type_plugins`` walks EPs, accepts a spec or a
    factory, and isolates failures."""

    def test_returns_spec_directly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        spec = JobTypeSpec(
            name="plugin_demo",
            params_schema={"type": "object", "properties": {}},
            compatible_executors=frozenset({"job_inproc"}),
            requires=frozenset(),
            description="demo",
            dispatch=lambda *args: None,
        )
        _patch_eps(monkeypatch, [_fake_ep("plugin_demo", spec)])

        assert get_job_type("plugin_demo") is spec
        assert "plugin_demo" in known_job_types()

    def test_accepts_factory_callable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        spec = JobTypeSpec(
            name="from_factory",
            params_schema={"type": "object", "properties": {}},
            compatible_executors=frozenset({"job_inproc"}),
            requires=frozenset(),
            description="d",
            dispatch=lambda *args: None,
        )

        def _factory() -> JobTypeSpec:
            return spec

        _patch_eps(monkeypatch, [_fake_ep("from_factory", _factory)])

        assert get_job_type("from_factory") is spec

    def test_broken_load_is_logged_and_skipped(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        broken = MagicMock(spec=["name", "value", "load"])
        broken.name = "broken_plugin"
        broken.load.side_effect = ImportError("intentional")

        good_spec = JobTypeSpec(
            name="good_plugin",
            params_schema={"type": "object", "properties": {}},
            compatible_executors=frozenset({"job_inproc"}),
            requires=frozenset(),
            description="d",
            dispatch=lambda *args: None,
        )

        _patch_eps(
            monkeypatch,
            [broken, _fake_ep("good_plugin", good_spec)],
        )

        with caplog.at_level("WARNING"):
            assert get_job_type("good_plugin") is good_spec
        # Broken plugin must be logged but not raise.
        assert any("broken_plugin" in rec.message for rec in caplog.records)

    def test_wrong_type_is_skipped(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _patch_eps(
            monkeypatch,
            [_fake_ep("bogus", "this is a string, not a JobTypeSpec")],
        )

        with caplog.at_level("WARNING"):
            assert get_job_type("bogus") is None
        assert any("bogus" in rec.message for rec in caplog.records)

    @pytest.mark.parametrize("name", ["derive", "heartbeat", "job_inproc", "embedder"])
    def test_plugin_cannot_shadow_worker_service(
        self,
        name: str,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        spec = JobTypeSpec(
            name=name,
            params_schema={"type": "object"},
            compatible_executors=frozenset({"job_inproc"}),
            requires=frozenset(),
            description="Conflicting provider",
            dispatch=lambda *args: None,
        )
        _patch_eps(monkeypatch, [_fake_ep("conflict", spec)])
        with caplog.at_level("WARNING"):
            assert get_job_type(name) is None
        assert name not in known_job_types()
        assert "conflicts with a worker service" in caplog.text

    def test_multiple_providers_cannot_choose_a_job_by_discovery_order(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        spec = JobTypeSpec(
            name="ambiguous",
            params_schema={"type": "object"},
            compatible_executors=frozenset({"job_inproc"}),
            requires=frozenset(),
            description="Duplicate job",
            dispatch=lambda *args: None,
        )
        _patch_eps(
            monkeypatch, [_fake_ep(key, spec) for key in ("one", "two", "three")]
        )
        with caplog.at_level("WARNING"):
            assert get_job_type("ambiguous") is None
        assert "ambiguous" not in known_job_types()
        assert "multiple providers" in caplog.text


class TestKnownJobTypes:
    def test_no_providers_means_no_jobs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_eps(monkeypatch, [])
        assert known_job_types() == []

    def test_plugins_append(self, monkeypatch: pytest.MonkeyPatch) -> None:
        spec = JobTypeSpec(
            name="aaa_first_alphabetically",
            params_schema={"type": "object", "properties": {}},
            compatible_executors=frozenset({"job_inproc"}),
            requires=frozenset(),
            description="d",
            dispatch=lambda *args: None,
        )
        _patch_eps(monkeypatch, [_fake_ep("aaa", spec)])
        names = known_job_types()
        assert names == ["aaa_first_alphabetically"]

    def test_unknown_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_eps(monkeypatch, [])
        assert get_job_type("definitely_not_a_real_job_type") is None
