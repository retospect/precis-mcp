"""Tests for the native mcp-dispatch ``load`` plugin (standard furniture)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult
from mcp_dispatch import BAD_INPUT, Bound, Dispatch, DispatchError, check

from precis.load.overlay import (
    BenchmarkScore,
    DisplayOverlay,
    OfferingOverlay,
)
from precis.load.plugin import Load, _interpret_query
from precis.mcpd.host import Host, build_dispatch
from precis.utils.llm.accounts import Pool
from tests._mcpd_drycall import PRECIS_TOOLS
from tests.mcpd_stub import text_of

NOW = datetime(2026, 12, 19, 18, 0, tzinfo=UTC)


def test_query_overrides_preserve_literal_terms() -> None:
    assert _interpret_query("Kimi", group="code", sort="coding") == (
        ["code"],
        "coding",
        ("kimi",),
    )
    assert _interpret_query("need reasoning planner", group="code", sort="pick") == (
        ["code"],
        "pick",
        (),
    )


def _as_text(result: str | CallToolResult) -> str:
    return result if isinstance(result, str) else text_of(result)


def _host_with_load() -> Host:
    dispatch = Dispatch(
        PRECIS_TOOLS, skill_search="words", builtin_skills=False, doc_limit=12_000
    )
    dispatch.add("load", Load)
    return Host(dispatch)


def _sample_overlay() -> DisplayOverlay:
    return DisplayOverlay(
        version=1,
        source="config:model-availability",
        offerings=(
            OfferingOverlay(
                key="gpt-6-3-astra@codex/codex",
                label="GPT-6.3 Astra",
                provider="codex",
                model="gpt-6.3-astra",
                effort=None,
                cleverness_rank=1,
                billing="subscription",
                pools=("llm:codex:weekly",),
                group="plan",
                vendor_class="openai",
                coding=BenchmarkScore(68.2, "terminal-bench"),
                reasoning=BenchmarkScore(66.9, "hle-diamond"),
            ),
            OfferingOverlay(
                key="gemini-4-neon@agy/agy",
                label="Gemini 4 Neon",
                provider="agy",
                model="gemini-4-neon",
                effort=None,
                cleverness_rank=2,
                billing="subscription",
                pools=("llm:agy:geminiweekly",),
                group="plan",
                vendor_class="google",
                coding=BenchmarkScore(61.2, "terminal-bench"),
                reasoning=BenchmarkScore(65.3, "hle-diamond"),
            ),
            OfferingOverlay(
                key="kimi-k3-1-pro@kimi/kimi",
                label="Kimi K3.1 Pro",
                provider="kimi",
                model="kimi-k3.1-pro",
                effort=None,
                cleverness_rank=3,
                billing="subscription",
                pools=("llm:kimi:monthly",),
                group="code",
                vendor_class="moonshot",
                coding=BenchmarkScore(59.0, "terminal-bench"),
                reasoning=BenchmarkScore(29.5, "hle-diamond"),
            ),
            OfferingOverlay(
                key="gemini-4-carbon@agy/agy",
                label="Gemini 4 Carbon",
                provider="agy",
                model="gemini-4-carbon",
                effort=None,
                cleverness_rank=4,
                billing="subscription",
                pools=("llm:agy:geminiweekly",),
                group="exec",
                vendor_class="google",
                coding=BenchmarkScore(64.5, "terminal-bench"),
                reasoning=BenchmarkScore(55.0, "hle-diamond"),
            ),
            OfferingOverlay(
                key="paid-model@devin/devin",
                label="Paid Model",
                provider="devin",
                model="paid-model",
                effort=None,
                cleverness_rank=5,
                billing="metered",
                price_label="$5/Mtok",
                pools=(),
                group="code",
                vendor_class="devin",
            ),
        ),
    )


def _pool(key: str, left: float, window_left: float, seconds: int = 604_800) -> Pool:
    return Pool(
        provider=key,
        capacity=1,
        refill_per_sec=1.0,
        tokens=1.0,
        daily_cap=None,
        cls="llm-api",
        unit="percent",
        limit_reported=100.0,
        used_reported=100.0 - left,
        remaining_reported=left,
        reported_at=NOW - timedelta(minutes=2),
        source="provider",
        confidence=None,
        reset_rule=f"rolling:{seconds}",
        resets_at=NOW + timedelta(seconds=seconds * window_left / 100),
        expires_at=None,
        parked_until=None,
        stale=False,
    )


def _wire_stub_view(monkeypatch: pytest.MonkeyPatch) -> None:
    from precis.load import hosts as load_hosts
    from precis.load import serving as load_serving
    from precis.load import view as load_view

    overlay = _sample_overlay()
    pools = {
        "llm:codex:weekly": _pool("llm:codex:weekly", left=36, window_left=32),
        "llm:agy:geminiweekly": _pool("llm:agy:geminiweekly", left=95, window_left=59),
        "llm:kimi:monthly": _pool(
            "llm:kimi:monthly", left=68, window_left=26, seconds=2_592_000
        ),
    }
    # Compute remaining time at the same instant as the sample pool resets.
    monkeypatch.setattr(
        "precis.load.plugin.PgLoadSource", partial(load_view.PgLoadSource, now=NOW)
    )
    monkeypatch.setattr(load_view, "_overlay", lambda _store: overlay)
    monkeypatch.setattr(load_view, "_pools", lambda _store: load_view.PoolBook(pools))
    monkeypatch.setattr(
        load_serving, "read", lambda _store, _now: load_serving.ServingBlock(())
    )
    monkeypatch.setattr(
        load_hosts, "read", lambda _store, _now: load_hosts.HostsBlock(())
    )
    monkeypatch.setattr(
        "precis.load.plugin._resolve_store", lambda _call: SimpleNamespace()
    )


def test_load_plugin_passes_mcp_dispatch_integrity_check() -> None:
    found = check.integrity(
        {"load": Load},
        tools=PRECIS_TOOLS,
        call=lambda: SimpleNamespace(store=None),
        builtin_skills=False,
        doc_limit=12_000,
    )
    assert found == [], "\n".join(found)


def test_default_host_registers_load_as_standard_furniture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.mcpd.kinds import all_kinds

    monkeypatch.delenv("PRECIS_KINDS_DISABLED", raising=False)
    assert all_kinds()["load"] is Load

    monkeypatch.setenv("PRECIS_KINDS_DISABLED", "load:disabled in test")
    assert "load" not in all_kinds()


def test_load_get_defaults_to_pick_toon_and_supports_filters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wire_stub_view(monkeypatch)
    host = _host_with_load()

    # Default call: sort="pick", format="toon", owned billing only.
    out = _as_text(host.execute("get", {"path": "load/get"}))
    assert out.startswith("# LOAD ")
    assert "Gemini 4 Neon" in out and "GPT-6.3 Astra" in out
    assert "Paid Model" not in out
    # pick puts Gemini 4 Neon (+0.42) ahead of GPT-6.3 Astra (+0.08) within plan.
    assert out.index("Gemini 4 Neon") < out.index("GPT-6.3 Astra")

    # Cross-vendor filter excludes openai.
    rev = _as_text(
        host.execute(
            "get",
            {"path": "load/get", "group": "plan", "exclude_vendor": "openai"},
        )
    )
    assert "Gemini 4 Neon" in rev
    assert "GPT-6.3 Astra" not in rev

    # billing="all" + format="json" includes metered offerings.
    raw = _as_text(
        host.execute("get", {"path": "load/get", "billing": "all", "format": "json"})
    )
    data = json.loads(raw)
    labels = [row["label"] for row in data["availability"]["rows"]]
    assert "Paid Model" in labels

    # format="text" renders human-readable text.
    txt = _as_text(host.execute("get", {"path": "load/get", "format": "text"}))
    assert "MODEL AVAILABILITY" in txt

    # Invalid billing raises clean BAD_INPUT refusal.
    err = _as_text(host.execute("get", {"path": "load/get", "billing": "bogus"}))
    assert "[error:BadInput]" in err
    assert 'get {"path": "load/get?"}' in err


def test_load_search_by_grouping_and_capability_phrases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wire_stub_view(monkeypatch)
    host = _host_with_load()

    # "need longterm planner" -> group="plan", sorted by pick (Gemini 4 Neon first).
    plan = _as_text(host.execute("search", {"t": "load", "q": "need longterm planner"}))
    assert "Gemini 4 Neon" in plan and "GPT-6.3 Astra" in plan
    assert "Kimi K3.1 Pro" not in plan and "Gemini 4 Carbon" not in plan
    assert plan.index("Gemini 4 Neon") < plan.index("GPT-6.3 Astra")

    # "need coder" -> group="code" (Kimi K3.1 Pro only among owned).
    coder = _as_text(host.execute("search", {"t": "load", "q": "need coder"}))
    assert "Kimi K3.1 Pro" in coder
    assert "Gemini 4 Neon" not in coder and "GPT-6.3 Astra" not in coder

    # "need reasoning magic" -> sort="reasoning" across all owned (Astra 66.9 > Neon 65.3 > Carbon 55.0 > Kimi 29.5).
    magic = _as_text(host.execute("search", {"t": "load", "q": "need reasoning magic"}))
    assert magic.index("GPT-6.3 Astra") < magic.index("Gemini 4 Neon")
    assert magic.index("Gemini 4 Neon") < magic.index("Gemini 4 Carbon")
    assert magic.index("Gemini 4 Carbon") < magic.index("Kimi K3.1 Pro")

    # "need executor" -> group="exec" (Gemini 4 Carbon).
    ex = _as_text(host.execute("search", {"t": "load", "q": "need executor"}))
    assert "Gemini 4 Carbon" in ex and "Kimi K3.1 Pro" not in ex

    # Direct model-name search ("kimi") filters matching rows directly.
    by_name = _as_text(host.execute("search", {"t": "load", "q": "kimi"}))
    assert "Kimi K3.1 Pro" in by_name and "GPT-6.3 Astra" not in by_name

    # Cross-vendor reviewer search combines phrase + exclude_vendor.
    rev = _as_text(
        host.execute(
            "search",
            {"t": "load", "q": "need longterm planner", "exclude_vendor": "openai"},
        )
    )
    assert "Gemini 4 Neon" in rev and "GPT-6.3 Astra" not in rev


def test_load_skill_examples_resolve_against_registry() -> None:
    skill = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "precis"
        / "data"
        / "skills"
        / "precis-load-help.md"
    ).read_text(encoding="utf-8")
    dispatch = Dispatch(
        PRECIS_TOOLS, skill_search="words", builtin_skills=False, doc_limit=12_000
    )
    dispatch.add("load", Load)
    calls = list(dispatch.registry.example_calls(skill))
    assert len(calls) >= 8
    for tool, args in calls:
        resolved = dispatch.registry.resolve(tool, args)
        assert isinstance(resolved, Bound), (tool, args)


def test_load_plugin_validates_bad_billing_directly() -> None:
    with pytest.raises(DispatchError) as caught:
        Load().get(SimpleNamespace(store=None), billing="bogus")
    assert caught.value.code == BAD_INPUT


def test_default_build_dispatch_includes_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PRECIS_KINDS_DISABLED", raising=False)
    reg = build_dispatch().registry
    assert "load" in reg.names()
    assert "load/get" in reg.help("load")
    assert reg.package("load").search is not None
