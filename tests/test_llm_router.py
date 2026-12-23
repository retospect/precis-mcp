"""Tests for :mod:`precis.utils.llm.router` — the routing seam.

DB-free and network-free: the tier→model table is pure env reads, the
transport selection is a pure function, and route is exercised by
monkeypatching the three wrappers so no real ``claude`` subprocess spawns
and no local transport wire is hit.

The resolver assertions double as the **behavior-preservation contract**
unit 4b relies on: each ``resolve_model(tier)`` must reproduce the default
the corresponding call site resolves to today.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import Message
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, Mock
from urllib.error import HTTPError, URLError

import pytest

from precis.utils.claude_agent import AgentResult, stream_terminal_reason
from precis.utils.claude_p import ClaudePResult
from precis.utils.llm import kimi, router
from precis.utils.llm.router import (
    LlmRequest,
    LlmResult,
    Tier,
    Transport,
    resolve_model,
    result_from_agent,
    result_from_claude_p,
    result_from_openai,
    route,
    select_transport,
    tier_from_str,
    transport_for_profile,
)


@pytest.mark.parametrize("mode", ["shadow", "on", "legacy", "broken"])
@pytest.mark.parametrize("gated", [False, True])
def test_decision_shadow_preserves_route_and_hash(
    monkeypatch: pytest.MonkeyPatch, mode: str, gated: bool
) -> None:
    """Shadow telemetry changes neither the provider nor the request blob."""
    from precis import route_log
    from precis.budget import meter
    from precis.utils.llm import decide, recipes

    req = LlmRequest(tier=Tier.SMALL, prompt="same request", source="shadow-test")
    rung = router.Rung(Transport.LOCAL, model="same-model")
    answer = LlmResult(
        text="same answer",
        model="same-model",
        tier=Tier.SMALL,
        cost_usd=0.125,
        turns_used=1,
        input_tokens=20,
        output_tokens=10,
    )
    provider = _FakeProv(answer)
    monkeypatch.setattr(router, "resolve_chain", lambda *a, **kw: [rung])
    monkeypatch.setattr(router, "_provider_for_ladder", lambda ladder: provider)
    monkeypatch.setattr(
        router, "_skip_unserved_local_rung", lambda ladder, model, **kw: ladder
    )
    monkeypatch.setattr(
        router, "_drop_unavailable_rungs", lambda ladder, model: (ladder, [])
    )
    monkeypatch.setattr(router, "_apply_cloud_throttle", lambda ladder: ladder)
    monkeypatch.setattr("precis.utils.llm.local_serving.acquire", lambda model: None)
    monkeypatch.setattr("precis.utils.llm.admit.check_dispatch", lambda *a, **kw: None)
    monkeypatch.setattr(
        "precis.budget.breaker.gate_tier", lambda *a, **kw: "cap" if gated else None
    )
    monkeypatch.setattr(meter, "active_store", lambda: object())
    monkeypatch.setattr(recipes, "lookup", lambda source: None)
    monkeypatch.setattr(route_log, "enabled", lambda: True)
    recorded: list[Any] = []

    def record(rec: Any) -> str:
        recorded.append(rec)
        return hashlib.sha256(rec.request_text.encode()).hexdigest()

    monkeypatch.setattr(route_log, "record_call", record)
    monkeypatch.setattr(decide, "mode_for", lambda task: "legacy")
    baseline = route(req)
    ledger = decide.Ledger((), {}, {}, frozenset(), datetime.now(UTC))
    loads: list[object] = []

    def load(store: object, **kwargs: Any) -> Any:
        assert mode != "legacy", "legacy must not load the decision ledger"
        loads.append(store)
        return ledger

    monkeypatch.setattr(decide, "ledger_from_store", load)
    monkeypatch.setattr(
        decide, "mode_for", lambda task: "shadow" if mode == "broken" else mode
    )
    if mode == "broken":

        def fail(*args: Any, **kwargs: Any) -> Any:
            raise ValueError("bad shadow")

        monkeypatch.setattr(decide, "decide", fail)
    result = route(req)
    assert (
        result.model,
        result.text,
        result.cost_usd,
        result.error,
        result.paused,
    ) == (
        baseline.model,
        baseline.text,
        baseline.cost_usd,
        baseline.error,
        baseline.paused,
    )
    assert result.request_hash == baseline.request_hash
    assert recorded[0].transport == recorded[1].transport
    assert req.features is None
    assert recorded[0].request_text == recorded[1].request_text
    assert provider.calls == (0 if gated else 2)
    stamp = recorded[1].features.get("decision")
    if mode in {"legacy", "broken"}:
        assert stamp is None
    else:
        assert stamp["mode"] == mode
        if mode == "on":
            # The stub ledger ranks nothing — the pick fell back.
            assert stamp["executed"] == "legacy-fallback"
            assert stamp["fallback_reason"].startswith("no-offering:")
        else:
            assert stamp["executed"] == "legacy"
            assert "fallback_reason" not in stamp
        assert "agree" in stamp and "claude_window" in stamp
        assert bool(recorded[1].features.get("gated")) == gated


def test_decision_projected_cost_does_not_mutate_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis import route_log

    request = LlmRequest(Tier.SMALL, prompt="cost", features={"caller": "kept"})
    answer = LlmResult(
        text="answer",
        model="m",
        tier=Tier.SMALL,
        cost_usd=0.5,
        turns_used=1,
        input_tokens=100,
        output_tokens=50,
    )
    decision: dict[str, Any] = {
        "chosen": {"price_in": 2.0, "price_out": 4.0},
        "legacy": {"chosen": {"price_in": 1.0, "price_out": 2.0}, "keys": []},
    }
    records: list[Any] = []
    monkeypatch.setattr(route_log, "enabled", lambda: True)
    monkeypatch.setattr(route_log, "record_call", lambda rec: records.append(rec))
    before = router._serialize_request(request)
    router._record_dispatch(
        request, answer, transport=Transport.LOCAL, duration_ms=1, decision=decision
    )
    stamp = records[0].features["decision"]
    assert stamp["projected_usd"] == pytest.approx(0.0004)
    assert stamp["actual_usd"] == pytest.approx(0.5)
    assert stamp["legacy"]["projected_usd"] == pytest.approx(0.0002)
    assert "projected_usd" not in decision
    assert "projected_usd" not in decision["legacy"]
    assert router._serialize_request(request) == before


def test_actual_usd_without_price(monkeypatch: pytest.MonkeyPatch) -> None:
    """actual_usd rides the logged decision whenever the wire reported a
    cost — a missing price card must not strip it."""
    from precis import route_log

    request = LlmRequest(Tier.SMALL, prompt="cost")
    answer = LlmResult(
        text="answer",
        model="m",
        tier=Tier.SMALL,
        cost_usd=0.5,
        turns_used=1,
        input_tokens=100,
        output_tokens=50,
    )
    decision: dict[str, Any] = {"chosen": {"price_in": None, "price_out": None}}
    records: list[Any] = []
    monkeypatch.setattr(route_log, "enabled", lambda: True)
    monkeypatch.setattr(route_log, "record_call", lambda rec: records.append(rec))
    router._record_dispatch(
        request, answer, transport=Transport.LOCAL, duration_ms=1, decision=decision
    )
    stamp = records[0].features["decision"]
    assert stamp["actual_usd"] == pytest.approx(0.5)
    assert "projected_usd" not in stamp


def test_local_decision_projected_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """A priced-at-0 local lane projects 0.0 — never drops the key — and an
    unreported cost stays absent."""
    from precis import route_log

    request = LlmRequest(Tier.SMALL, prompt="cost")
    answer = LlmResult(
        text="answer",
        model="m",
        tier=Tier.SMALL,
        cost_usd=None,
        turns_used=1,
        input_tokens=100,
        output_tokens=50,
    )
    decision: dict[str, Any] = {
        "chosen": {"price_in": 0.0, "price_out": 0.0},
        "legacy": {"chosen": {"price_in": 0.0, "price_out": 0.0}, "keys": []},
    }
    records: list[Any] = []
    monkeypatch.setattr(route_log, "enabled", lambda: True)
    monkeypatch.setattr(route_log, "record_call", lambda rec: records.append(rec))
    router._record_dispatch(
        request, answer, transport=Transport.LOCAL, duration_ms=1, decision=decision
    )
    stamp = records[0].features["decision"]
    assert stamp["projected_usd"] == 0.0
    assert stamp["legacy"]["projected_usd"] == 0.0
    assert "actual_usd" not in stamp


def test_shadow_pin_alias_remapped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pinned local-only alias is remapped onto the hosted small model the
    rung will actually call — shadow and legacy then land on the same lane."""
    from precis.budget import meter
    from precis.utils.llm import decide, recipes

    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://hosted.example/v1")
    monkeypatch.setenv("PRECIS_LOCAL_SMALL_HOSTED_MODEL", "z-ai/glm-4.7-flash")
    monkeypatch.delenv("PRECIS_LLM_MODEL_SMALL", raising=False)
    hosted = decide.Offering(
        "z-ai/glm-4.7-flash@openai_compat/metered",
        "z-ai/glm-4.7-flash",
        adapter="openai_compat",
        price_in=0.06,
        price_out=0.06,
    )
    local = decide.Offering(
        "summarizer@local/local",
        "summarizer",
        adapter="local",
        billing="local",
        locality="local",
        live=True,
    )
    led = decide.Ledger((hosted, local), {}, {}, frozenset(), datetime.now(UTC))
    monkeypatch.setattr(meter, "active_store", lambda: object())
    monkeypatch.setattr(decide, "ledger_from_store", lambda *a, **kw: led)
    monkeypatch.setattr(decide, "mode_for", lambda task: "shadow")
    monkeypatch.setattr(recipes, "lookup", lambda source: None)
    rung = router.Rung(Transport.OPENAI_COMPAT, model="z-ai/glm-4.7-flash")
    req = LlmRequest(Tier.SMALL, prompt="pin", source="shadow-test", model="summarizer")
    stamp = router.shadow_decision(req, [rung], "summarizer", [])
    assert stamp is not None
    assert stamp["agree"] is True


@pytest.mark.parametrize("gated", [False, True])
def test_decision_streaming_logs_shadow(
    monkeypatch: pytest.MonkeyPatch, gated: bool
) -> None:
    import asyncio

    from precis import route_log

    rung = router.Rung(Transport.CLAUDE_AGENT, model="stream-model")
    monkeypatch.setattr(router, "resolve_chain", lambda *a, **kw: [rung])
    monkeypatch.setattr(
        router, "_drop_unavailable_rungs", lambda ladder, model: (ladder, [])
    )
    monkeypatch.setattr(router, "_apply_cloud_throttle", lambda ladder: ladder)
    monkeypatch.setattr(router, "_quota_fallback_ladder", lambda *a: None)
    monkeypatch.setattr("precis.utils.llm.local_serving.acquire", lambda model: None)
    monkeypatch.setattr("precis.utils.llm.admit.check_dispatch", lambda *a, **kw: None)
    monkeypatch.setattr(
        "precis.budget.breaker.gate_tier", lambda *a, **kw: "cap" if gated else None
    )
    stamp: dict[str, Any] = {"executed": "legacy", "mode": "shadow"}
    monkeypatch.setattr(router, "_shadow_decision", lambda *a: stamp)
    records: list[Any] = []
    monkeypatch.setattr(route_log, "enabled", lambda: True)
    monkeypatch.setattr(route_log, "record_call", lambda rec: records.append(rec))

    async def stream(req: LlmRequest, *, model: str) -> LlmResult:
        assert not gated
        return LlmResult("streamed", 0.1, 1, model, Tier.BIG)

    async def on_event(event: dict[str, Any]) -> None:
        pass

    monkeypatch.setattr(router, "_dispatch_claude_agent_async", stream)
    result = asyncio.run(
        router.dispatch_async(
            LlmRequest(Tier.BIG, prompt="stream", tools_needed=True, on_event=on_event)
        )
    )
    assert result.paused is gated
    assert len(records) == 1
    assert records[0].features["decision"] == (
        stamp if gated else {**stamp, "actual_usd": 0.1}
    )


# ── mode `on` apply (td568209): the chooser's pick runs once, ladder on failure ──


def _on_harness(
    monkeypatch: pytest.MonkeyPatch,
    *,
    offerings: tuple[Any, ...] = (),
    accounts: dict[str, Any] | None = None,
    pools: dict[str, Any] | None = None,
    mode: str = "on",
) -> list[Any]:
    """Shared wiring for the apply tests: a stubbed decision ledger (the
    real ``decide()`` runs on it), passthrough rung filters, admitting
    gates, captured route-log rows."""
    from precis import route_log
    from precis.budget import meter
    from precis.utils.llm import decide, recipes

    ledger = decide.Ledger(
        offerings, accounts or {}, pools or {}, frozenset(), datetime.now(UTC)
    )
    monkeypatch.setattr(meter, "active_store", lambda: object())
    monkeypatch.setattr(decide, "ledger_from_store", lambda *a, **kw: ledger)
    monkeypatch.setattr(decide, "mode_for", lambda task: mode)
    monkeypatch.setattr(recipes, "lookup", lambda source: None)
    monkeypatch.setattr(router, "_apply_cloud_throttle", lambda ladder: ladder)
    monkeypatch.setattr(
        router, "_skip_unserved_local_rung", lambda ladder, model, **kw: ladder
    )
    monkeypatch.setattr(
        router, "_drop_unavailable_rungs", lambda ladder, model: (ladder, [])
    )
    monkeypatch.setattr(router, "_quota_fallback_ladder", lambda *a: None)
    monkeypatch.setattr("precis.utils.llm.local_serving.acquire", lambda model: None)
    monkeypatch.setattr("precis.utils.llm.admit.check_dispatch", lambda *a, **kw: None)
    monkeypatch.setattr("precis.budget.breaker.gate_tier", lambda *a, **kw: None)
    monkeypatch.setattr(route_log, "enabled", lambda: True)
    recorded: list[Any] = []
    monkeypatch.setattr(route_log, "record_call", lambda rec: recorded.append(rec))
    return recorded


def _free_pick(model: str = "chosen-model") -> Any:
    """A free offering on a behind pool — capacity class 0, so it outranks
    a ``local`` legacy rung 0 (capacity 1)."""
    from precis.utils.llm import decide

    return decide.Offering(
        f"{model}@openai_compat/none",
        model,
        adapter="openai_compat",
        billing="free",
        capacity_class="free",
        price_in=0.0,
        price_out=0.0,
        pool_keys=("p",),
    )


def _behind_pool() -> dict[str, Any]:
    from precis.utils.llm.accounts import Pacing

    return {"p": Pacing("behind", 0.5, 0.95, None, None)}


def _wire_providers(monkeypatch: pytest.MonkeyPatch, chosen: Any, legacy: Any) -> None:
    """``provider_for`` maps the chosen wire to its fake; the legacy ladder
    dispatches its own fake through ``_provider_for_ladder``."""
    monkeypatch.setattr(router, "_provider_for_ladder", lambda ladder: legacy)
    monkeypatch.setattr(
        router,
        "provider_for",
        lambda transport, *, bare=False: (
            chosen if transport is Transport.OPENAI_COMPAT else legacy
        ),
    )


@pytest.mark.parametrize("mode", ["on", "embedding"])
def test_active_decide_mode_runs_the_chosen_offering(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    recorded = _on_harness(
        monkeypatch, offerings=(_free_pick(),), pools=_behind_pool(), mode=mode
    )
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://hosted.example/v1")
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [router.Rung(Transport.LOCAL, model="legacy-model")],
    )
    chosen = _FakeProv(_ok("chosen answer", model="chosen-model"))
    legacy = _FakeProv(_ok("legacy answer", model="legacy-model"))
    _wire_providers(monkeypatch, chosen, legacy)
    out = route(LlmRequest(Tier.SMALL, prompt="x", source="apply-test"))
    assert out.error is None and out.text == "chosen answer"
    assert chosen.calls == 1 and legacy.calls == 0
    assert len(recorded) == 1
    rec = recorded[0]
    assert rec.model == "chosen-model" and rec.transport == "openai_compat"
    assert rec.features["decision"]["executed"] == "decision"


@pytest.mark.parametrize("chosen_available", [True, False])
def test_embedding_tries_chooser_when_legacy_rungs_are_unavailable(
    monkeypatch: pytest.MonkeyPatch, chosen_available: bool
) -> None:
    recorded = _on_harness(
        monkeypatch, offerings=(_free_pick(),), pools=_behind_pool(), mode="embedding"
    )
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://hosted.example/v1")
    unavailable = router.Rung(Transport.OPENAI_COMPAT, profile="missing-profile")
    monkeypatch.setattr(router, "resolve_chain", lambda *a, **kw: [unavailable])
    monkeypatch.setattr(
        router,
        "_drop_unavailable_rungs",
        lambda ladder, model: ([], [(unavailable, "missing profile")]),
    )
    if not chosen_available:
        monkeypatch.delenv("PRECIS_LLM_BASE_URL")
    chosen = _FakeProv(_ok("chosen answer", model="chosen-model"))
    legacy = _FakeProv(_ok("legacy answer", model="legacy-model"))
    _wire_providers(monkeypatch, chosen, legacy)

    out = route(LlmRequest(Tier.SMALL, prompt="x", task_kind="claim.dedup"))

    assert legacy.calls == 0
    assert len(recorded) == 1
    if chosen_available:
        assert out.error is None and out.text == "chosen answer"
        assert chosen.calls == 1
        assert recorded[0].features["decision"]["executed"] == "decision"
    else:
        assert out.paused and out.reason_class == "transport"
        assert out.error is not None and "no usable rung" in out.error
        assert chosen.calls == 0
        assert recorded[0].features["decision"]["executed"] == "legacy-fallback"


@pytest.mark.parametrize("mode", ["on", "embedding"])
def test_chooser_filters_offerings_per_profile_not_per_adapter(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """One legacy openai_compat rung fails its host check (its profile does
    not resolve) beside a healthy local rung. The probe must exclude only
    the offerings whose own dispatch rung fails the same check — the
    ledger's well-profiled openai_compat offering still dispatches, even
    though the dead-profile one outranks it."""
    from precis.utils.llm import accounts, decide

    good_profile = router.ProviderProfile(
        "good-profile",
        "https://hosted.example/v1",
        None,
        "metered",
        None,
        None,
        None,
        None,
        None,
    )
    monkeypatch.setattr(
        router,
        "resolve_profile",
        lambda name: good_profile if name == "good-profile" else None,
    )

    def _account(name: str, profile: str) -> accounts.Account:
        return accounts.Account(
            name=name,
            vendor="v",
            plan="subscription",
            adapter="openai_compat",
            profile=profile,
            api_key_ref=None,
            concurrency=1,
            task_classes=(),
            models=(),
            default_model=None,
            enabled=True,
            entitlement={},
            privacy={},
            promo_expiry=None,
            pools=("p",),
            updated_at=datetime.now(UTC),
        )

    def _offering(key: str, model: str, account: str) -> Any:
        return decide.Offering(
            key,
            model,
            adapter="openai_compat",
            account=account,
            billing="free",
            capacity_class="free",
            price_in=0.0,
            price_out=0.0,
            pool_keys=("p",),
        )

    offerings = (
        # Ranks first on the key tie-break — kept, it would be the pick.
        _offering("a-dead@openai_compat/acct-bad", "dead-model", "acct-bad"),
        _offering("b-good@openai_compat/acct-good", "chosen-model", "acct-good"),
    )
    recorded = _on_harness(
        monkeypatch,
        offerings=offerings,
        accounts={
            "acct-bad": _account("acct-bad", "missing-profile"),
            "acct-good": _account("acct-good", "good-profile"),
        },
        pools=_behind_pool(),
        mode=mode,
    )
    local_rung = router.Rung(Transport.LOCAL, model="legacy-model")
    dead_rung = router.Rung(Transport.OPENAI_COMPAT, profile="missing-profile")
    monkeypatch.setattr(
        router, "resolve_chain", lambda *a, **kw: [dead_rung, local_rung]
    )
    monkeypatch.setattr(
        router,
        "_drop_unavailable_rungs",
        lambda ladder, model: ([local_rung], [(dead_rung, "profile missing")]),
    )
    chosen = _FakeProv(_ok("chosen answer", model="chosen-model"))
    legacy = _FakeProv(_ok("legacy answer", model="legacy-model"))
    _wire_providers(monkeypatch, chosen, legacy)

    out = route(LlmRequest(Tier.SMALL, prompt="x", task_kind="claim.dedup"))

    assert out.error is None and out.text == "chosen answer"
    assert chosen.calls == 1 and legacy.calls == 0
    assert len(recorded) == 1
    assert recorded[0].model == "chosen-model"
    assert recorded[0].features["decision"]["executed"] == "decision"


def test_on_mode_failing_choice_falls_back_to_the_ladder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed pick gets one errored row, then the ladder serves the call."""
    recorded = _on_harness(monkeypatch, offerings=(_free_pick(),), pools=_behind_pool())
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://hosted.example/v1")
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [router.Rung(Transport.LOCAL, model="legacy-model")],
    )
    chosen = _FakeProv(_err("chosen boom", model="chosen-model"))
    legacy = _FakeProv(_ok("legacy answer", model="legacy-model"))
    _wire_providers(monkeypatch, chosen, legacy)
    out = route(LlmRequest(Tier.SMALL, prompt="x", source="apply-test"))
    assert out.error is None and out.text == "legacy answer"
    # Exactly one chosen attempt — never a retry.
    assert chosen.calls == 1 and legacy.calls == 1
    assert len(recorded) == 2
    attempt, final = recorded
    assert attempt.errored and attempt.model == "chosen-model"
    assert attempt.transport == "openai_compat"
    assert attempt.features["decision"]["executed"] == "decision"
    assert final.features["decision"]["executed"] == "legacy-fallback"
    assert final.features["decision"]["fallback_reason"].startswith("error:")


@pytest.mark.parametrize("kind", ["no-slot", "down", "gate"])
def test_on_mode_no_capacity_falls_back(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A gate or slot refusal on the pick logs a gated attempt row, then the
    ladder runs — nothing is ever dispatched on the refused rung. A ``down``
    slot (gr622031: every served endpoint marked down) escapes the same way —
    the outage advances the ladder like capacity, it does not re-dial."""
    recorded = _on_harness(monkeypatch, offerings=(_free_pick(),), pools=_behind_pool())
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://hosted.example/v1")
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [router.Rung(Transport.LOCAL, model="legacy-model")],
    )
    if kind in ("no-slot", "down"):
        from precis.utils.llm import local_serving as ls

        monkeypatch.setattr(
            ls,
            "acquire",
            lambda m: (
                ls.LocalSlot(
                    host="h",
                    resource=f"llm:{m}",
                    reserved=False,
                    paused=True,
                    down=kind == "down",
                    endpoint=("http://203.0.113.9:8080/v1" if kind == "down" else None),
                )
                if m == "chosen-model"
                else None
            ),
        )
    else:
        monkeypatch.setattr(
            "precis.budget.breaker.gate_tier",
            lambda tier, **kw: (
                "cap tripped" if kw.get("transport") == "openai_compat" else None
            ),
        )
    chosen = _FakeProv(_ok("chosen answer", model="chosen-model"))
    legacy = _FakeProv(_ok("legacy answer", model="legacy-model"))
    _wire_providers(monkeypatch, chosen, legacy)
    out = route(LlmRequest(Tier.SMALL, prompt="x", source="apply-test"))
    assert out.error is None and out.text == "legacy answer"
    assert chosen.calls == 0 and legacy.calls == 1
    assert len(recorded) == 2
    attempt, final = recorded
    assert attempt.errored and attempt.features.get("gated") is True
    assert attempt.features["decision"]["executed"] == "decision"
    assert final.features["decision"]["executed"] == "legacy-fallback"
    assert final.features["decision"]["fallback_reason"].startswith(f"{kind}:")


def test_on_mode_unresolvable_offering_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An adapter naming no Transport (and an empty ranking) falls back."""
    from precis.utils.llm import decide

    bad = decide.Offering(
        "bad@kimi_tree/none",
        "bad-model",
        adapter="kimi_tree",
        billing="free",
        capacity_class="free",
        price_in=0.0,
        price_out=0.0,
        pool_keys=("p",),
    )
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://hosted.example/v1")
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [router.Rung(Transport.LOCAL, model="legacy-model")],
    )
    legacy = _FakeProv(_ok("legacy answer", model="legacy-model"))
    monkeypatch.setattr(router, "_provider_for_ladder", lambda ladder: legacy)
    for offerings, want in (((bad,), "unresolved:"), ((), "no-offering:")):
        recorded = _on_harness(monkeypatch, offerings=offerings, pools=_behind_pool())
        out = route(LlmRequest(Tier.SMALL, prompt="x", source="apply-test"))
        assert out.error is None and out.text == "legacy answer"
        assert legacy.calls == 1
        legacy.calls = 0
        assert recorded[-1].features["decision"]["executed"] == "legacy-fallback"
        assert recorded[-1].features["decision"]["fallback_reason"].startswith(want)


def test_on_mode_agreeing_choice_runs_the_ladder_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pick that IS rung 0 runs through the normal path once — a second
    attempt on the same rung would be an added retry."""
    from precis.utils.llm import decide

    same = decide.Offering(
        "legacy-model@local/local",
        "legacy-model",
        adapter="local",
        billing="local",
        capacity_class="local",
        locality="local",
        live=True,
        price_in=0.0,
        price_out=0.0,
    )
    recorded = _on_harness(monkeypatch, offerings=(same,))
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [router.Rung(Transport.LOCAL, model="legacy-model")],
    )
    chosen = _FakeProv(_ok("chosen answer", model="legacy-model"))
    legacy = _FakeProv(_ok("legacy answer", model="legacy-model"))
    _wire_providers(monkeypatch, chosen, legacy)
    out = route(LlmRequest(Tier.SMALL, prompt="x", source="apply-test"))
    assert out.error is None and legacy.calls == 1
    assert len(recorded) == 1
    assert recorded[0].features["decision"]["executed"] == "decision"


def test_on_mode_chosen_dispatch_uses_remapped_served_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chosen rung's dispatch must run with the reserved slot's
    ``served_model``, not the offering's own model — ``decide.rung_for``
    always sets ``rung.model`` to ``offering.model``, and
    ``FailoverProvider.run`` prefers a set ``rung.model`` over the
    ``call_model`` it was given, which discards the remap."""
    from precis.utils.llm import local_serving as ls

    recorded = _on_harness(
        monkeypatch, offerings=(_free_pick("offering-model"),), pools=_behind_pool()
    )
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://hosted.example/v1")
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [router.Rung(Transport.LOCAL, model="legacy-model")],
    )
    monkeypatch.setattr(
        ls,
        "acquire",
        lambda m: ls.LocalSlot(
            host="h",
            resource=f"llm:{m}",
            reserved=True,
            paused=False,
            endpoint="http://local-host:1234",
            served_model="served-model-x",
        ),
    )
    chosen = _FakeProv(_ok("chosen answer", model="served-model-x"))
    legacy = _FakeProv(_ok("legacy answer", model="legacy-model"))
    _wire_providers(monkeypatch, chosen, legacy)
    out = route(LlmRequest(Tier.SMALL, prompt="x", source="apply-test"))
    assert out.error is None and out.text == "chosen answer"
    assert chosen.calls == 1 and legacy.calls == 0
    assert chosen.model_seen == "served-model-x"
    assert len(recorded) == 1
    assert recorded[0].model == "served-model-x"


def test_on_mode_content_error_does_not_fall_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `content` verdict is the answer — the ladder would only re-buy it."""
    recorded = _on_harness(monkeypatch, offerings=(_free_pick(),), pools=_behind_pool())
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://hosted.example/v1")
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [router.Rung(Transport.LOCAL, model="legacy-model")],
    )
    chosen = _FakeProv(
        LlmResult(
            text="",
            cost_usd=None,
            turns_used=None,
            model="chosen-model",
            tier=Tier.SMALL,
            error="the model refused",
            reason_class="content",
        )
    )
    legacy = _FakeProv(_ok("legacy answer", model="legacy-model"))
    _wire_providers(monkeypatch, chosen, legacy)
    out = route(LlmRequest(Tier.SMALL, prompt="x", source="apply-test"))
    assert out.error == "the model refused"
    assert chosen.calls == 1 and legacy.calls == 0
    assert len(recorded) == 1
    assert recorded[0].errored
    assert recorded[0].features["decision"]["executed"] == "decision"


@pytest.mark.parametrize(
    "case", ["pin", "keyword", "transport", "placement", "cloud_disabled"]
)
def test_on_mode_ineligible_calls_stay_legacy(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Pinned, keyword-routed, transport-fenced, placement-mismatched and
    cloud-throttled calls keep ``executed: legacy`` with no fallback
    reason — the chosen offering never dispatches outside the filters
    the legacy ladder already applied to its own rung 0."""
    from precis.utils.llm import decide

    if case == "placement":
        # decide()'s own ranking (decide._rejection) only ever rejects a
        # *local* placement pin against a cloud offering — there is no
        # analogous check for a *cloud* pin against a local offering, so
        # the chooser can still hand _run_chosen a local pick here;
        # _run_chosen's own placement re-check is the only thing that
        # catches it.
        offerings: tuple[Any, ...] = (
            decide.Offering(
                "local-model@local/local",
                "local-model",
                adapter="local",
                billing="local",
                capacity_class="free",
                locality="local",
                live=True,
                price_in=0.0,
                price_out=0.0,
                pool_keys=("p",),
            ),
        )
    else:
        offerings = (_free_pick(),)
    recorded = _on_harness(monkeypatch, offerings=offerings, pools=_behind_pool())
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://hosted.example/v1")
    monkeypatch.setattr(
        "precis.utils.llm.keyword_route.match_request", lambda req: None
    )
    if case == "cloud_disabled":
        from precis.utils.llm import live_config

        monkeypatch.setattr(live_config, "cloud_enabled", lambda: False)
    if case == "transport":
        ladder = [router.Rung(Transport.CLAUDE_P, model="legacy-model")]
        req = LlmRequest(
            Tier.SMALL,
            prompt="x",
            source="apply-test",
            require_transport=Transport.CLAUDE_P,
        )
    elif case == "placement":
        # A cloud rung so _apply_placement's own pre-dispatch "the chain
        # has no cloud rung" gate (router._route_inner) doesn't refuse
        # the call outright before _apply_chosen ever runs.
        ladder = [router.Rung(Transport.CLAUDE_P, model="legacy-model")]
        req = LlmRequest(Tier.SMALL, prompt="x", source="apply-test", placement="cloud")
    else:
        ladder = [router.Rung(Transport.LOCAL, model="legacy-model")]
        req = LlmRequest(
            Tier.SMALL,
            prompt="x",
            source="apply-test",
            model="pin-model" if case == "pin" else None,
            keyword_rule="code:1" if case == "keyword" else None,
        )
    monkeypatch.setattr(router, "resolve_chain", lambda *a, **kw: ladder)
    chosen = _FakeProv(_ok("chosen answer", model="chosen-model"))
    legacy = _FakeProv(_ok("legacy answer", model="legacy-model"))
    _wire_providers(monkeypatch, chosen, legacy)
    out = route(req)
    assert out.error is None and legacy.calls == 1
    if case == "pin":
        assert legacy.model_seen == "pin-model"
    assert len(recorded) == 1
    stamp = recorded[0].features["decision"]
    assert stamp["executed"] == "legacy"
    assert "fallback_reason" not in stamp


def test_shadow_rows_are_unchanged_by_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mode `shadow` is byte-for-byte: the stamp ``shadow_decision`` builds
    is the row's decision feature, untouched by the apply path."""
    recorded = _on_harness(
        monkeypatch, offerings=(_free_pick(),), pools=_behind_pool(), mode="shadow"
    )
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://hosted.example/v1")
    ladder = [router.Rung(Transport.LOCAL, model="legacy-model")]
    monkeypatch.setattr(router, "resolve_chain", lambda *a, **kw: ladder)
    chosen = _FakeProv(_ok("chosen answer", model="chosen-model"))
    legacy = _FakeProv(_ok("legacy answer", model="legacy-model"))
    _wire_providers(monkeypatch, chosen, legacy)
    req = LlmRequest(Tier.SMALL, prompt="x", source="apply-test")
    expected = router.shadow_decision(req, ladder, "legacy-model", [])
    out = route(req)
    assert out.error is None and legacy.calls == 1 and chosen.calls == 0
    assert len(recorded) == 1
    stamp = recorded[0].features["decision"]
    assert stamp == expected
    assert stamp["executed"] == "legacy"
    assert "fallback_reason" not in stamp


def test_on_mode_tallies_the_breaker_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """One logical call = one outcome row: the pick's probe never tallies,
    a chosen success writes ``served`` here, a fallback leaves the tally
    to the legacy gate."""
    _on_harness(monkeypatch, offerings=(_free_pick(),), pools=_behind_pool())
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://hosted.example/v1")
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [router.Rung(Transport.LOCAL, model="legacy-model")],
    )
    gate_tallies: list[bool] = []

    def gate(tier: Any, **kw: Any) -> None:
        gate_tallies.append(bool(kw.get("tally")))
        return None

    monkeypatch.setattr("precis.budget.breaker.gate_tier", gate)
    outcomes: list[str] = []
    monkeypatch.setattr(
        router, "_tally_gate", lambda req, outcome: outcomes.append(outcome)
    )
    chosen = _FakeProv(_ok("chosen answer", model="chosen-model"))
    legacy = _FakeProv(_ok("legacy answer", model="legacy-model"))
    _wire_providers(monkeypatch, chosen, legacy)
    out = route(LlmRequest(Tier.SMALL, prompt="x", source="apply-test"))
    assert out.error is None
    # The probe alone (tally=False) plus the written success tally.
    assert gate_tallies == [False]
    assert outcomes == ["served"]
    # A failed pick tallies nothing; the legacy gate's own tally stands.
    chosen._result = _err("chosen boom", model="chosen-model")
    out = route(LlmRequest(Tier.SMALL, prompt="y", source="apply-test"))
    assert out.error is None
    assert gate_tallies == [False, False, True]
    assert outcomes == ["served"]


# ── tier_from_str: stored-value degrade over the capability tiers + placement chains Phase C removal ──


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # live capability-tier strings round-trip.
        ("frontier", Tier.FRONTIER),
        ("big", Tier.BIG),
        ("medium", Tier.MEDIUM),
        ("small", Tier.SMALL),
        # the five retired legacy strings degrade onto their analogue rather
        # than raising, so a pre-Phase-C stored value (a quest meta.loop.tier /
        # a baked job meta.params.tier) keeps resolving.
        ("cloud-super", Tier.FRONTIER),
        ("cloud-mid", Tier.BIG),
        ("cloud-small", Tier.MEDIUM),
        ("local-small", Tier.SMALL),
        ("local-big", Tier.BIG),
    ],
)
def test_tier_from_str_live_and_legacy(value: str, expected: Tier) -> None:
    assert tier_from_str(value) is expected


def test_tier_from_str_unknown_falls_back_to_default(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # An unrecognized value (typo / future tier) must not raise — it logs and
    # falls back to the caller-supplied default (MEDIUM by default).
    assert tier_from_str("nonsense-tier") is Tier.MEDIUM
    assert tier_from_str("nonsense-tier", default=Tier.SMALL) is Tier.SMALL
    assert any("unrecognized tier" in r.message for r in caplog.records)


# ── resolve_model: defaults reproduce current call sites ───────────────


@pytest.mark.parametrize(
    ("tier", "expected"),
    [
        # the pinned plan_tick._model_alias defaults. FRONTIER's default is
        # the consolidated opus-4.8 reasoning tier (reviewers / dream /
        # fix-gripe / generic claude_agent all resolve it).
        (Tier.FRONTIER, "claude-opus-5-5"),
        (Tier.BIG, "claude-sonnet-5-5"),
        (Tier.MEDIUM, "claude-haiku-5-5"),
        # the local summarizer alias (LlmConfig.model default).
        (Tier.SMALL, "summarizer"),
    ],
)
def test_resolve_model_defaults(
    tier: Tier, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Clear every override so we observe the compiled-in defaults.
    for var in (
        "PRECIS_MODEL_OPUS",
        "PRECIS_MODEL_SONNET",
        "PRECIS_MODEL_HAIKU",
        "PRECIS_SUMMARIZE_MODEL",
    ):
        monkeypatch.delenv(var, raising=False)
    assert resolve_model(tier) == expected


@pytest.mark.parametrize(
    ("tier", "env_var"),
    [
        (Tier.FRONTIER, "PRECIS_MODEL_OPUS"),
        (Tier.BIG, "PRECIS_MODEL_SONNET"),
        (Tier.MEDIUM, "PRECIS_MODEL_HAIKU"),
        (Tier.SMALL, "PRECIS_SUMMARIZE_MODEL"),
    ],
)
def test_resolve_model_env_override(
    tier: Tier, env_var: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(env_var, "pinned-model-x")
    assert resolve_model(tier) == "pinned-model-x"


def test_tier_table_is_total() -> None:
    # The import-time assert already guards this; make it an explicit test
    # so a future tier without a resolver row fails loudly here too. The 4
    # capability tiers (FRONTIER/BIG/MEDIUM/SMALL) are the only Tier members
    # since capability tiers + placement chains Phase C retired the 5 location-coupled legacy ones.
    assert set(router._TIER_MODEL) == set(Tier)
    assert len(Tier) == 4


# ── select_transport: (tier, tools_needed) → transport ─────────────────


@pytest.mark.parametrize(
    ("tier", "tools_needed", "expected"),
    [
        (Tier.SMALL, False, Transport.LOCAL),
        (Tier.SMALL, True, Transport.LOCAL),  # SMALL is tool-less
        (Tier.MEDIUM, False, Transport.CLAUDE_P),
        (Tier.MEDIUM, True, Transport.CLAUDE_AGENT),
        (Tier.BIG, False, Transport.CLAUDE_P),
        (Tier.BIG, True, Transport.CLAUDE_AGENT),
        (Tier.FRONTIER, False, Transport.CLAUDE_P),
        (Tier.FRONTIER, True, Transport.CLAUDE_AGENT),
    ],
)
def test_select_transport(tier: Tier, tools_needed: bool, expected: Transport) -> None:
    assert select_transport(tier, tools_needed=tools_needed) is expected


def test_transport_for_profile() -> None:
    from precis.utils.prompt.model import Profile

    # AGENT ⇒ tools ⇒ claude_agent; HELPER ⇒ no tools ⇒ claude_p.
    assert transport_for_profile(Profile.AGENT, Tier.BIG) is Transport.CLAUDE_AGENT
    assert transport_for_profile(Profile.HELPER, Tier.MEDIUM) is Transport.CLAUDE_P


# ── LlmResult normalization from each wrapper's raw shape ──────────────


def test_result_from_agent() -> None:
    raw = AgentResult(
        final_text="done thinking",
        cost_usd=0.42,
        duration_s=3.1,
        turns_used=5,
        raw_stdout="<stream-json>",
        terminal_reason="max_turns",
        input_tokens=3555,
        output_tokens=4,
        cache_read_tokens=0,
        cache_creation_tokens=46653,
    )
    got = result_from_agent(raw, model="claude-opus-5-5", tier=Tier.FRONTIER)
    assert got == LlmResult(
        text="done thinking",
        cost_usd=0.42,
        turns_used=5,
        model="claude-opus-5-5",
        tier=Tier.FRONTIER,
        duration_s=3.1,  # preserved for dream/review telemetry
        # The raw stream + terminal reason ride through so a caller (plan_tick)
        # can keep a debuggable transcript and map an exhaustion to a resume.
        raw_text="<stream-json>",
        terminal_reason="max_turns",
        # Token telemetry rides through unchanged — see AgentResult's matching
        # fields for the "trailing result event, already cumulative" note.
        input_tokens=3555,
        output_tokens=4,
        cache_read_tokens=0,
        cache_creation_tokens=46653,
    )
    assert got.error is None


def test_result_from_agent_usage_defaults_none() -> None:
    """An ``AgentResult`` built without the new token fields (e.g. the
    text/stub path) propagates ``None`` for all four onto ``LlmResult`` —
    never a false zero."""
    raw = AgentResult(final_text="ok", cost_usd=None, duration_s=0.0, turns_used=None)
    got = result_from_agent(raw, model="claude-opus-5-5", tier=Tier.FRONTIER)
    assert got.input_tokens is None
    assert got.output_tokens is None
    assert got.cache_read_tokens is None
    assert got.cache_creation_tokens is None


# ── result_from_agent: account-quota-exhaustion final text (gr345336) ──
#
# Anthropic gives this no structural signal — a quota-exhausted run exits
# 0 with a completely ordinary-looking stream-json result event; the
# model's own final text just happens to BE the quota notice. Before this
# fix, result_from_agent passed that text through untouched, so every
# caller (quest_tick, plan_tick, …) treated a paused account exactly like
# a model that produced unparseable prose.


@pytest.mark.parametrize(
    "quota_text",
    [
        "Claude AI usage limit reached|1757203200",
        "You've hit your weekly limit · resets 11am (UTC)",
        "You've hit your session limit · resets 3:40pm (America/Los_Angeles)",
        "You're out of extra usage · resets 11am (UTC)",
    ],
)
def test_result_from_agent_quota_text_pauses_with_quota_kind(
    quota_text: str,
) -> None:
    raw = AgentResult(final_text=quota_text, cost_usd=0.0, duration_s=0.5, turns_used=1)
    got = result_from_agent(raw, model="claude-sonnet-5-5", tier=Tier.BIG)
    assert got.paused is True
    assert got.quota_exhausted is True
    assert got.error is not None and quota_text in got.error


def test_result_from_agent_quota_wording_drift_still_pauses() -> None:
    """A fourth, never-seen-before wording that still anchors on one of the
    known lead-in phrases ("usage limit" / "out of extra usage") is caught
    too — the detector is deliberately wording-loose, not an exact-string
    match against the three known messages."""
    raw = AgentResult(
        final_text="Your account's usage limit was reached for today.",
        cost_usd=0.0,
        duration_s=0.5,
        turns_used=1,
    )
    got = result_from_agent(raw, model="claude-sonnet-5-5", tier=Tier.BIG)
    assert got.paused is True
    assert got.quota_exhausted is True


def test_result_from_agent_long_answer_quoting_quota_phrase_not_paused() -> None:
    """A long, legitimate answer that merely QUOTES a quota-exhaustion
    phrase (e.g. summarizing what the error looked like) must not be
    swallowed as a pause — only a final text that IS (close to) just the
    notice classifies."""
    long_answer = (
        "Here's a summary of today's work. At one point the sandbox agent "
        "hit a rate limit and printed 'You've hit your weekly limit · "
        "resets 11am (UTC)' before I retried it manually and it went "
        "through fine. " + ("Additional legitimate analysis follows. " * 5)
    )
    raw = AgentResult(
        final_text=long_answer, cost_usd=1.0, duration_s=3.0, turns_used=2
    )
    got = result_from_agent(raw, model="claude-sonnet-5-5", tier=Tier.BIG)
    assert got.paused is False
    assert got.quota_exhausted is False
    assert got.error is None
    assert got.text == long_answer


def test_result_from_agent_quota_notice_with_completed_terminal_reason_pauses() -> None:
    """gr345366: current CLIs end a quota-notice run with
    ``terminal_reason='completed'`` (and ``is_error``/429), so
    :func:`stream_terminal_reason` reports ``'completed'``, not ``None``.
    The quota check must still fire — a ``None``-only guard let the notice
    through as an unparseable answer and rested qu164903 on 2026-10-01.
    The result event below is the prod stream's, trimmed."""
    notice = "You're out of extra usage · resets 11am (UTC)"
    stream = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "api_error_status": 429,
            "num_turns": 1,
            "result": notice,
            "stop_reason": "stop_sequence",
            "total_cost_usd": 0,
            "terminal_reason": "completed",
        }
    )
    terminal = stream_terminal_reason(stream)
    assert terminal == "completed"
    raw = AgentResult(
        final_text=notice,
        cost_usd=0.0,
        duration_s=0.5,
        turns_used=1,
        raw_stdout=stream,
        terminal_reason=terminal,
    )
    got = result_from_agent(raw, model="claude-sonnet-5-5", tier=Tier.BIG)
    assert got.paused is True
    assert got.quota_exhausted is True


def test_result_from_agent_quota_text_on_abnormal_exit_not_paused() -> None:
    """The quota check only fires on a CLEAN run — an abnormal exit
    (``terminal_reason`` set) already has its own handling; a coincidental
    quota-looking fragment in a max-turns cutoff's partial text must not
    be reclassified out from under that path."""
    raw = AgentResult(
        final_text="You've hit your weekly limit · resets 11am (UTC)",
        cost_usd=0.1,
        duration_s=1.0,
        turns_used=1,
        terminal_reason="max_turns",
    )
    got = result_from_agent(raw, model="claude-sonnet-5-5", tier=Tier.BIG)
    assert got.quota_exhausted is False
    assert got.paused is False


@pytest.mark.parametrize(
    "quota_text",
    [
        "Claude AI usage limit reached|1757203200",
        "You've hit your weekly limit · resets 11am (UTC)",
        "You're out of extra usage · resets 11am (UTC)",
    ],
)
def test_result_from_claude_p_quota_text_pauses_with_quota_kind(
    quota_text: str,
) -> None:
    """gr345366: quest_tick's tick/commit/compress calls carry no
    ``tools_needed`` so they ride ``CLAUDE_P``, which had none of the
    gr345336 classification — the quota notice fell through to
    ``extract_json_object`` and the tick FAILED instead of pausing."""
    raw = ClaudePResult(data={}, raw_stdout=quota_text, cost_usd=0.0, text=quota_text)
    got = result_from_claude_p(raw, model="claude-sonnet-5-5", tier=Tier.BIG)
    assert got.paused is True
    assert got.quota_exhausted is True
    assert got.error is not None and quota_text in got.error


def test_result_from_claude_p_parsed_json_never_classifies_as_quota() -> None:
    """A reply that parsed into ``data`` is an answer, whatever its text
    says — the sniff only runs on a bare-text reply."""
    raw = ClaudePResult(
        data={"note": "You're out of extra usage · resets 11am (UTC)"},
        raw_stdout="{}",
        cost_usd=0.0,
        text="You're out of extra usage · resets 11am (UTC)",
    )
    got = result_from_claude_p(raw, model="claude-sonnet-5-5", tier=Tier.BIG)
    assert got.paused is False
    assert got.quota_exhausted is False


def test_result_from_claude_p() -> None:
    raw = ClaudePResult(
        data={"verdict": "ok"},
        raw_stdout='{"verdict": "ok"}',
        cost_usd=0.01,
    )
    got = result_from_claude_p(raw, model="claude-haiku-5-5", tier=Tier.MEDIUM)
    # text is the raw stdout (JSON block lives inside); turns None.
    assert got.text == '{"verdict": "ok"}'
    assert got.cost_usd == 0.01
    assert got.turns_used is None
    assert got.tier is Tier.MEDIUM
    assert got.data == {"verdict": "ok"}  # parsed dict preserved for judges


@dataclass
class _FakeOpenAI:
    """Duck type of llm_summarize.LlmResult (text + total/prompt/completion)."""

    text: str
    total_tokens: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


def test_result_from_openai() -> None:
    raw = _FakeOpenAI(text="a gloss", total_tokens=120)
    got = result_from_openai(raw, model="summarizer", tier=Tier.SMALL)
    # local proxy reports tokens, not dollars ⇒ cost_usd None.
    assert got.text == "a gloss"
    assert got.cost_usd is None
    assert got.turns_used is None
    assert got.model == "summarizer"
    assert got.tier is Tier.SMALL


def test_result_from_openai_maps_prompt_completion_split() -> None:
    # The OpenAI-shaped usage split (llm_summarize.LlmResult.prompt_tokens /
    # .completion_tokens) rides straight onto input_tokens/output_tokens —
    # no cache split is invented (a local/OpenRouter completion's usage block
    # carries none).
    raw = _FakeOpenAI(
        text="a gloss", total_tokens=120, prompt_tokens=100, completion_tokens=20
    )
    got = result_from_openai(raw, model="summarizer", tier=Tier.SMALL)
    assert got.input_tokens == 100
    assert got.output_tokens == 20
    assert got.cache_read_tokens is None
    assert got.cache_creation_tokens is None


def test_result_from_openai_missing_split_leaves_tokens_none() -> None:
    # A bare .text-only fake (no prompt/completion attrs) must not fabricate
    # zeros — getattr leniency keeps this None, not 0.
    class _BareText:
        text = "bare"

    got = result_from_openai(_BareText(), model="summarizer", tier=Tier.SMALL)
    assert got.input_tokens is None
    assert got.output_tokens is None


# ── route: routes to the right transport (wrappers monkeypatched) ────


def test_dispatch_cloud_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: dict[str, object] = {}

    def fake_agent(prompt: str, **kwargs: object) -> AgentResult:
        calls["prompt"] = prompt
        calls["model"] = kwargs.get("model")
        return AgentResult(
            final_text="agent out", cost_usd=1.0, duration_s=1.0, turns_used=3
        )

    monkeypatch.setattr(router, "call_claude_agent", fake_agent)
    monkeypatch.delenv("PRECIS_MODEL_SONNET", raising=False)

    out = route(LlmRequest(tier=Tier.BIG, prompt="hi", tools_needed=True))

    assert out.text == "agent out"
    assert out.turns_used == 3
    assert out.duration_s == 1.0  # telemetry preserved through route
    assert out.error is None
    assert calls["prompt"] == "hi"
    assert calls["model"] == "claude-sonnet-5-5"  # resolved from tier


def test_dispatch_agent_forwards_disallowed_tools_and_log_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The new LlmRequest knobs reach call_claude_agent byte-for-byte, so a
    migrated call site (dream / CAD / follow-up) keeps its behavior."""
    seen: dict[str, object] = {}

    def fake_agent(prompt: str, **kwargs: object) -> AgentResult:
        seen.update(kwargs)
        return AgentResult(final_text="ok", cost_usd=None, duration_s=0.0, turns_used=1)

    monkeypatch.setattr(router, "call_claude_agent", fake_agent)
    sentinel_store = object()

    route(
        LlmRequest(
            tier=Tier.FRONTIER,
            prompt="x",
            tools_needed=True,
            disallowed_tools=("WebFetch", "WebSearch"),
            log_event=(sentinel_store, 42, "dream"),
            output_format="stream-json",
        )
    )
    assert seen["disallowed_tools"] == ("WebFetch", "WebSearch")
    assert seen["log_event"] == (sentinel_store, 42, "dream")
    assert seen["output_format"] == "stream-json"


def test_dispatch_agent_overlay_carries_producing_job_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr537773: a claude_agent request naming a ``source`` reaches the
    provider with ``PRECIS_CURRENT_SOURCE`` in its overlay (the ledger's
    ``tool_calls.source``), without mutating the caller's dict; a caller-set
    value wins; no source and no overlay passes ``None`` through."""
    seen: list[dict[str, str] | None] = []

    def fake_agent(prompt: str, **kwargs: Any) -> AgentResult:
        seen.append(kwargs["env_overlay"])
        return AgentResult(final_text="ok", cost_usd=None, duration_s=0.0, turns_used=1)

    monkeypatch.setattr(router, "call_claude_agent", fake_agent)

    mine = {"PRECIS_CURRENT_AGENTLOG": "9"}
    route(
        LlmRequest(
            tier=Tier.BIG,
            prompt="x",
            tools_needed=True,
            source="dream",
            env_overlay=mine,
        )
    )
    assert seen.pop() == {
        "PRECIS_CURRENT_AGENTLOG": "9",
        "PRECIS_CURRENT_SOURCE": "dream",
    }
    assert mine == {"PRECIS_CURRENT_AGENTLOG": "9"}  # caller's dict untouched

    route(
        LlmRequest(
            tier=Tier.BIG,
            prompt="x",
            tools_needed=True,
            source="dream",
            env_overlay={"PRECIS_CURRENT_SOURCE": "custom"},
        )
    )
    assert seen.pop() == {"PRECIS_CURRENT_SOURCE": "custom"}

    route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True, source="dream"))
    assert seen.pop() == {"PRECIS_CURRENT_SOURCE": "dream"}

    route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True))
    assert seen.pop() is None


def test_openai_tools_binds_source_from_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The OPENAI_TOOLS path binds ``req.source`` into the tick ContextVar."""
    from precis.utils import inproc_context
    from precis.utils.llm.openai_tools import AgentLoopResult
    from precis.utils.llm.router import _dispatch_openai_tools

    seen: list[inproc_context.TickContext | None] = []

    def fake_loop(**k: Any) -> AgentLoopResult:
        seen.append(inproc_context.current())
        return AgentLoopResult(
            final_text="",
            turns_used=1,
            tool_calls_made=0,
            total_tokens=None,
            stop_reason="stop",
        )

    monkeypatch.setattr("precis.utils.llm.router.run_oss_tool_loop", fake_loop)
    _dispatch_openai_tools(
        LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True, source="dream"), "m"
    )
    ctx = seen.pop()
    assert ctx is not None
    assert ctx.source == "dream"


def test_dispatch_agent_max_tokens_truncates_post_hoc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``claude_agent`` has no completion-length flag (``call_claude_agent``
    accepts no such kwarg — only ``--max-turns`` / ``--max-budget-usd``), so a
    caller-pinned ``max_tokens`` can't reach a real generation-time stop.
    :class:`~precis.utils.llm.router.ClaudeAgentProvider` instead truncates the
    final text post-hoc to (roughly) that word budget — the regression this
    guards is a migrated cloud pass (meditation/briefing/cards) silently losing
    its pre-router-migration litellm cap entirely (gripe: post-ship review of
    8eb59b86)."""

    def fake_agent(prompt: str, **kwargs: object) -> AgentResult:
        # No max_tokens kwarg reaches call_claude_agent — the CLI has none.
        assert "max_tokens" not in kwargs
        return AgentResult(
            final_text=" ".join(f"word{i}" for i in range(1, 101)),
            cost_usd=1.0,
            duration_s=1.0,
            turns_used=1,
        )

    monkeypatch.setattr(router, "call_claude_agent", fake_agent)

    out = route(
        LlmRequest(
            tier=Tier.FRONTIER,
            prompt="hi",
            tools_needed=True,
            max_tokens=14,  # ~10 words at the 1.4 tokens/word ratio
        )
    )

    assert out.error is None
    words = out.text.split()
    assert len(words) <= 10
    assert words[0] == "word1"  # truncated from the front, not reordered


def test_dispatch_agent_no_max_tokens_leaves_text_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``max_tokens=None`` (the default — no call site sets it before this
    fix) must not truncate — byte-identical to today for every caller that
    hasn't opted in."""
    long_text = " ".join(f"word{i}" for i in range(1, 101))

    def fake_agent(prompt: str, **kwargs: object) -> AgentResult:
        return AgentResult(
            final_text=long_text, cost_usd=1.0, duration_s=1.0, turns_used=1
        )

    monkeypatch.setattr(router, "call_claude_agent", fake_agent)

    out = route(LlmRequest(tier=Tier.FRONTIER, prompt="hi", tools_needed=True))

    assert out.text == long_text


def test_dispatch_cloud_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: dict[str, object] = {}

    def fake_p(prompt: str, **kwargs: object) -> ClaudePResult:
        calls["model"] = kwargs.get("model")
        return ClaudePResult(
            data={"ok": True}, raw_stdout='{"ok": true}', cost_usd=0.02
        )

    monkeypatch.setattr(router, "call_claude_p", fake_p)
    monkeypatch.delenv("PRECIS_MODEL_HAIKU", raising=False)

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="judge this", tools_needed=False))

    assert out.text == '{"ok": true}'
    assert out.turns_used is None
    assert calls["model"] == "claude-haiku-5-5"


# ── gr255847: claude_p rung 0 tier-aware default max_usd ────────────────
#
# Before this fix every claude_p (rung 0) dispatch fell through to
# claude_p.py's own Haiku-sized _DEFAULT_MAX_USD=0.10 regardless of tier, so
# a real BIG/FRONTIER call busted its budget on essentially every call and
# guaranteed a failover to the claude_agent rung. router._claude_p_max_usd
# resolves LlmRequest.max_usd > PRECIS_CLAUDE_MAX_USD (env) > the per-tier
# default table — see router._CLAUDE_P_TIER_MAX_USD.


def _fake_claude_p_capturing(
    calls: dict[str, object],
) -> Callable[..., ClaudePResult]:
    def fake_p(prompt: str, **kwargs: object) -> ClaudePResult:
        calls["max_usd"] = kwargs.get("max_usd")
        return ClaudePResult(
            data={"ok": True}, raw_stdout='{"ok": true}', cost_usd=0.02
        )

    return fake_p


def test_claude_p_big_tier_defaults_to_two_dollars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A BIG-tier claude_p rung with no explicit max_usd and no env override
    must get the tier default (2.00), not claude_p.py's Haiku-sized 0.10 —
    the guaranteed-fail probe this gripe is about."""
    calls: dict[str, object] = {}
    monkeypatch.setattr(router, "call_claude_p", _fake_claude_p_capturing(calls))
    monkeypatch.delenv("PRECIS_CLAUDE_MAX_USD", raising=False)

    out = route(LlmRequest(tier=Tier.BIG, prompt="judge this", tools_needed=False))

    assert out.error is None
    assert calls["max_usd"] == 2.00


def test_claude_p_env_override_wins_over_tier_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PRECIS_CLAUDE_MAX_USD must still win over the router's tier default —
    the env knob cannot go dead just because the router now always supplies
    a non-None max_usd."""
    calls: dict[str, object] = {}
    monkeypatch.setattr(router, "call_claude_p", _fake_claude_p_capturing(calls))
    monkeypatch.setenv("PRECIS_CLAUDE_MAX_USD", "3.25")

    out = route(LlmRequest(tier=Tier.BIG, prompt="judge this", tools_needed=False))

    assert out.error is None
    assert calls["max_usd"] == 3.25


def test_claude_p_explicit_max_usd_wins_over_env_and_tier_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit LlmRequest.max_usd beats both the env override and the
    tier default — the strongest signal in the precedence chain."""
    calls: dict[str, object] = {}
    monkeypatch.setattr(router, "call_claude_p", _fake_claude_p_capturing(calls))
    monkeypatch.setenv("PRECIS_CLAUDE_MAX_USD", "3.25")

    out = route(
        LlmRequest(tier=Tier.BIG, prompt="judge this", tools_needed=False, max_usd=0.42)
    )

    assert out.error is None
    assert calls["max_usd"] == 0.42


def test_claude_p_small_tier_keeps_existing_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SMALL is unchanged by this fix: still the original 0.10 default.

    Exercised against ``_claude_p_max_usd`` directly rather than through
    ``route`` — ``select_transport`` always sends SMALL to the local/hosted-
    OSS transport (never ``claude_p``), so a real SMALL dispatch never
    reaches this resolver in production; the table entry still needs
    covering since :class:`ClaudePProvider` would use it if a caller ever
    constructed one directly for SMALL (tests, a future rung).
    """
    monkeypatch.delenv("PRECIS_CLAUDE_MAX_USD", raising=False)

    got = router._claude_p_max_usd(
        LlmRequest(tier=Tier.SMALL, prompt="judge this", tools_needed=False)
    )

    assert got == 0.10


def test_claude_p_tier_max_usd_table_is_total() -> None:
    """Every :class:`Tier` must have a row — an added tier without one is a
    load-time failure via the module's own totality assert, but pin the
    values here too so a silent edit is caught at test time."""
    assert router._CLAUDE_P_TIER_MAX_USD == {
        Tier.SMALL: 0.10,
        Tier.MEDIUM: 0.50,
        Tier.BIG: 2.00,
        Tier.FRONTIER: 5.00,
    }


# ── gr696218: claude_p rung 0 tier-aware default timeout ───────────────


def _fake_claude_p_capturing_timeout(
    calls: dict[str, object],
) -> Callable[..., ClaudePResult]:
    def fake_p(prompt: str, **kwargs: object) -> ClaudePResult:
        calls["timeout_s"] = kwargs.get("timeout_s")
        return ClaudePResult(
            data={"ok": True}, raw_stdout='{"ok": true}', cost_usd=0.02
        )

    return fake_p


def test_claude_p_medium_tier_defaults_to_300s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A MEDIUM request without overrides passes 300 s to the subprocess adapter."""
    calls: dict[str, object] = {}
    monkeypatch.setattr(
        router, "call_claude_p", _fake_claude_p_capturing_timeout(calls)
    )
    monkeypatch.delenv("PRECIS_CLAUDE_TIMEOUT_S", raising=False)

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="judge this", tools_needed=False))

    assert out.error is None
    assert calls["timeout_s"] == 300.0


def test_claude_p_env_timeout_wins_over_tier_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PRECIS_CLAUDE_TIMEOUT_S must still win over the router's tier
    default — the env knob cannot go dead just because the router now
    always supplies a non-None timeout."""
    calls: dict[str, object] = {}
    monkeypatch.setattr(
        router, "call_claude_p", _fake_claude_p_capturing_timeout(calls)
    )
    monkeypatch.setenv("PRECIS_CLAUDE_TIMEOUT_S", "45")

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="judge this", tools_needed=False))

    assert out.error is None
    assert calls["timeout_s"] == 45.0


def test_claude_p_explicit_timeout_wins_over_env_and_tier_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit LlmRequest.timeout_s beats both the env override and
    the tier default — the strongest signal in the precedence chain (a
    chain rung's stamped ``timeout_s`` rides this slot too)."""
    calls: dict[str, object] = {}
    monkeypatch.setattr(
        router, "call_claude_p", _fake_claude_p_capturing_timeout(calls)
    )
    monkeypatch.setenv("PRECIS_CLAUDE_TIMEOUT_S", "45")

    out = route(
        LlmRequest(
            tier=Tier.MEDIUM, prompt="judge this", tools_needed=False, timeout_s=7.0
        )
    )

    assert out.error is None
    assert calls["timeout_s"] == 7.0


def test_claude_p_tier_timeout_table_is_total() -> None:
    """Every :class:`Tier` must have a row — an added tier without one is a
    load-time failure via the module's own totality assert, but pin the
    values here too so a silent edit is caught at test time."""
    assert router._CLAUDE_P_TIER_TIMEOUT_S == {
        Tier.SMALL: 120.0,
        Tier.MEDIUM: 300.0,
        Tier.BIG: 600.0,
        Tier.FRONTIER: 600.0,
    }


def test_dispatch_local(monkeypatch: pytest.MonkeyPatch) -> None:
    # Patch the lazily-imported LlmClient so no server is hit.
    import precis.utils.llm.local_client as summ

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            seen["model"] = getattr(config, "model", None)

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            seen["messages"] = messages
            return _FakeOpenAI(text="local gloss", total_tokens=42)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.delenv("PRECIS_SUMMARIZE_MODEL", raising=False)
    monkeypatch.delenv("PRECIS_SUMMARIZE_LLM_URL", raising=False)

    out = route(LlmRequest(tier=Tier.SMALL, prompt="summarize me"))

    assert out.text == "local gloss"
    assert out.cost_usd is None
    assert out.model == "glm-4.7-flash"
    assert seen["model"] == "glm-4.7-flash"
    assert seen["messages"] == [{"role": "user", "content": "summarize me"}]


def test_dispatch_local_uses_explicit_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import precis.utils.llm.local_client as summ

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            pass

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            seen["messages"] = messages
            return _FakeOpenAI(text="x")

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]

    route(LlmRequest(tier=Tier.SMALL, messages=msgs))

    assert seen["messages"] == msgs


def test_dispatch_local_threads_max_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller-pinned ``max_tokens`` overrides the LlmConfig default so a
    migrated direct-``LlmClient`` pass (paper_glossary=2000) keeps its budget."""
    import precis.utils.llm.local_client as summ

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            seen["max_tokens"] = getattr(config, "max_tokens", None)

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            return _FakeOpenAI(text="x", total_tokens=1)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.delenv("PRECIS_SUMMARIZE_MAX_TOKENS", raising=False)

    route(LlmRequest(tier=Tier.SMALL, prompt="p", max_tokens=2000))
    assert seen["max_tokens"] == 2000

    # Unset ⇒ the env/config default (220) — byte-identical to today.
    route(LlmRequest(tier=Tier.SMALL, prompt="p"))
    assert seen["max_tokens"] == 220


# ── capability tiers + placement chains gen-param passthrough: per-tier thinking/temperature defaults ──


@pytest.mark.parametrize(
    ("tier", "expected"),
    [
        (Tier.SMALL, (False, 0.0)),
        (Tier.MEDIUM, (True, None)),
        (Tier.BIG, (True, None)),
        (Tier.FRONTIER, (True, None)),
    ],
)
def test_tier_gen_defaults(tier: Tier, expected: tuple[bool, float | None]) -> None:
    """SMALL (a categorizer) wants thinking off + temperature 0 so it never
    burns reasoning tokens on a one-line judgment; every other tier wants
    thinking on + the provider's own temperature default."""
    assert router._tier_gen_defaults(tier) == expected


def test_tier_gen_defaults_table_is_total() -> None:
    assert set(router._TIER_GEN_DEFAULTS) == set(Tier)


def test_dispatch_local_threads_tier_gen_default_temperature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SMALL resolves to temperature 0.0 — the LlmConfig default this
    replaces was hardcoded, now it's tier-driven."""
    import precis.utils.llm.local_client as summ

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            seen["temperature"] = getattr(config, "temperature", "MISSING")

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            return _FakeOpenAI(text="x", total_tokens=1)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)

    route(LlmRequest(tier=Tier.SMALL, prompt="p"))
    assert seen["temperature"] == 0.0


def test_dispatch_local_explicit_temperature_overrides_tier_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit LlmRequest.temperature wins over the tier default."""
    import precis.utils.llm.local_client as summ

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            seen["temperature"] = getattr(config, "temperature", "MISSING")

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            return _FakeOpenAI(text="x", total_tokens=1)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)

    route(LlmRequest(tier=Tier.SMALL, prompt="p", temperature=0.85))
    assert seen["temperature"] == 0.85

    # Unset ⇒ back to the tier default.
    route(LlmRequest(tier=Tier.SMALL, prompt="p"))
    assert seen["temperature"] == 0.0


def test_dispatch_claude_p_forwards_explicit_thinking_not_temperature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``temperature`` is a no-op on the claude transports — never raised,
    never reaching the ``claude -p`` call. A *caller-pinned* ``thinking``
    IS forwarded on claude_p (off ⇒ ``MAX_THINKING_TOKENS=0`` in the child
    env, gr506762); ``claude_agent`` still has no such knob."""
    calls: dict[str, object] = {}

    def fake_p(prompt: str, **kwargs: object) -> ClaudePResult:
        calls["kwargs"] = kwargs
        return ClaudePResult(data={"ok": True}, raw_stdout='{"ok": true}', cost_usd=0.0)

    monkeypatch.setattr(router, "call_claude_p", fake_p)

    out = route(
        LlmRequest(tier=Tier.FRONTIER, prompt="x", thinking=False, temperature=0.9)
    )
    assert out.error is None
    kwargs = calls["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["thinking"] is False
    assert "temperature" not in kwargs


def test_dispatch_claude_p_tier_default_thinking_stays_off_the_wire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Thinking-off is a per-job opt-in, not a tier property: a request
    that leaves ``thinking`` unset inherits the tier default — SMALL's
    ``False`` exists for the *local* thinking-only rung — and forwarding
    that fill to ``claude -p`` (``MAX_THINKING_TOKENS=0``) darkened
    thinking on every claude_p rung the tier landed on. Only a
    caller-pinned value (:attr:`LlmRequest.thinking_explicit`) forwards."""
    calls: list[dict[str, object]] = []

    def fake_p(prompt: str, **kwargs: object) -> ClaudePResult:
        calls.append(kwargs)
        return ClaudePResult(data={"ok": True}, raw_stdout='{"ok": true}', cost_usd=0.0)

    monkeypatch.setattr(router, "call_claude_p", fake_p)
    # select_transport never sends SMALL to claude_p, so force the rung the
    # way prod does — a chain override (an llm.op.<source> / llm.chain.<tier>
    # row lands here identically).
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **k: [router.Rung(Transport.CLAUDE_P, model="claude-haiku-5-5")],
    )

    # SMALL's (False, 0.0) tier default fills `thinking` but never forwards.
    out = route(LlmRequest(tier=Tier.SMALL, prompt="x"))
    assert out.error is None
    assert calls[-1]["thinking"] is None

    # A non-SMALL tier's defaulted True is masked the same way.
    out = route(LlmRequest(tier=Tier.FRONTIER, prompt="x"))
    assert out.error is None
    assert calls[-1]["thinking"] is None

    # The opt-in (measure_accept / table_recipe pin): caller-pinned False
    # still reaches the wire even on a SMALL-tier request.
    out = route(LlmRequest(tier=Tier.SMALL, prompt="x", thinking=False))
    assert out.error is None
    assert calls[-1]["thinking"] is False


def test_dispatch_local_routes_to_served_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reserved local slot that declares a direct ``endpoint`` (llama-swap)
    overrides the local route's URL + model — the Phase-2 litellm-retire flip.
    """
    import precis.utils.llm.local_client as summ
    from precis.utils.llm import local_serving as ls

    # A reserved slot carrying a direct endpoint + server-side model name.
    monkeypatch.setattr(
        ls,
        "acquire",
        lambda model: ls.LocalSlot(
            host="h",
            resource=f"llm:{model}",
            reserved=True,
            paused=False,
            endpoint="http://127.0.0.1:11445/v1",
            served_model="qwen3-next-80b-a3b-q4_k_m",
        ),
    )
    monkeypatch.setattr(ls, "release", lambda slot: None)

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            seen["url"] = getattr(config, "url", None)
            seen["model"] = getattr(config, "model", None)

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            return _FakeOpenAI(text="local gloss", total_tokens=7)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.delenv("PRECIS_SUMMARIZE_MODEL", raising=False)

    out = route(LlmRequest(tier=Tier.SMALL, prompt="hi"))

    # URL + model came from the slot's endpoint, not the litellm proxy default.
    assert seen["url"] == "http://127.0.0.1:11445/v1"
    assert seen["model"] == "qwen3-next-80b-a3b-q4_k_m"
    assert out.model == "qwen3-next-80b-a3b-q4_k_m"


@pytest.mark.parametrize(("platform", "port"), [("darwin", 11445), ("linux", 11444)])
def test_dispatch_local_slot_without_endpoint_uses_llama_swap(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    port: int,
) -> None:
    """A capacity-only slot lets the default alias reach llama-swap."""
    import precis.utils.llm.local_client as summ
    from precis.utils.llm import local_serving as ls

    monkeypatch.setattr(
        ls,
        "acquire",
        lambda model: ls.LocalSlot(
            host="h", resource=f"llm:{model}", reserved=True, paused=False
        ),
    )
    monkeypatch.setattr(ls, "release", lambda slot: None)
    monkeypatch.setattr(router.sys, "platform", platform)

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            seen["url"] = getattr(config, "url", None)
            seen["model"] = getattr(config, "model", None)

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            return _FakeOpenAI(text="x")

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.delenv("PRECIS_SUMMARIZE_MODEL", raising=False)
    monkeypatch.delenv("PRECIS_SUMMARIZE_LLM_URL", raising=False)

    route(LlmRequest(tier=Tier.SMALL, prompt="hi"))

    assert seen["url"] == f"http://127.0.0.1:{port}/v1"
    assert seen["model"] == "glm-4.7-flash"


def test_dispatch_acquires_slot_under_chain_rung_model_not_tier_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """capacity-valve blocker 2: the local slot must be acquired under the model
    rung 0 will *actually* serve (the chain rung's ``qwen3.5-9b-q4_k_m``), not the
    pre-chain tier/source alias (``summarizer``). ``resource_slots``/``served_by``
    are keyed on the served id, so acquiring under the alias always missed the
    slot → no endpoint → the local rung hit the default loopback wire and failed
    over to cloud, so SMALL never served local despite a resident 9B. Before the
    fix ``acquire`` saw ``"summarizer"`` and this slot lookup missed; now it sees
    the rung's served id and the call lands local."""
    import precis.utils.llm.local_client as summ
    from precis.utils.llm import local_serving as ls

    # SMALL chain: local 9B first (its served id ≠ the tier default "summarizer"),
    # cloud glm second — the shape prod runs.
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda tier: (
            [
                {
                    "placement": "local",
                    "model": "qwen3.5-9b-q4_k_m",
                    "transport": "local",
                },
                {
                    "placement": "cloud",
                    "model": "z-ai/glm-4.7-flash",
                    "transport": "openai_compat",
                },
            ]
            if tier is Tier.SMALL
            else None
        ),
    )
    monkeypatch.delenv(
        "PRECIS_SUMMARIZE_MODEL", raising=False
    )  # tier default = summarizer
    # The cloud fallback rung is openai_compat — needs a real base url or
    # resolve_chain's PRECIS_LLM_BASE_URL guard (gr259631) degrades the
    # whole chain, including the local rung 0 this test is exercising.
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")

    acquired: list[str] = []

    def fake_acquire(model: str) -> ls.LocalSlot:
        acquired.append(model)
        # Serve only the rung's real id — the alias must never reach here.
        return ls.LocalSlot(
            host="maple",
            resource=f"llm:{model}",
            reserved=True,
            paused=False,
            endpoint="http://127.0.0.1:11445/v1",
            served_model="qwen3.5-9b-q4_k_m",
        )

    monkeypatch.setattr(ls, "acquire", fake_acquire)
    monkeypatch.setattr(ls, "release", lambda slot: None)
    # This host serves the rung's local model — model the serving side completely
    # so the serving-aware prune (`_skip_unserved_local_rung`, which consults
    # `served_locally`) keeps rung 0 rather than dropping it to cloud. In prod
    # `served_locally` and `acquire` share the same cached served-set, so a faked
    # serving `acquire` implies a True `served_locally`; without this the prune
    # reads the ambient (unseeded) store and non-deterministically drops the rung.
    monkeypatch.setattr(ls, "served_locally", lambda model: True)

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            seen["url"] = getattr(config, "url", None)
            seen["model"] = getattr(config, "model", None)

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            return _FakeOpenAI(text="local judged it", total_tokens=9)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)

    out = route(LlmRequest(tier=Tier.SMALL, prompt="classify me"))

    # THE regression: the slot was looked up under the rung's served id, not the
    # pre-chain "summarizer" alias.
    assert acquired == ["qwen3.5-9b-q4_k_m"]
    # …and so the call landed on the local llama-swap endpoint, not the cloud rung.
    assert out.text == "local judged it"
    assert out.error is None
    assert out.placement == "local"
    assert seen["url"] == "http://127.0.0.1:11445/v1"
    assert seen["model"] == "qwen3.5-9b-q4_k_m"


def test_drain_refusal_names_the_served_rung_not_the_tier_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr575071: a drain-refused slot must name the served rung —
    ``openai/gpt-oss-120b``, the id ``resource_slots``/``served_by`` are keyed
    on — not the pre-chain tier/source alias (``summarizer``). Prod's
    "worker draining" rows were logged under ``glm-4.7-flash``/
    ``claude-sonnet-5-5`` (the alias leaking into the refusal), which read as a
    per-model outage in router-readiness checks. The decide path already
    names ``serve_model`` (``_gated_attempt``); the ``_route_inner`` drain
    branch did not."""
    from precis.utils.llm import local_serving as ls

    # SMALL chain: local gpt-oss first (its served id ≠ the tier default
    # "summarizer"), cloud glm second — the shape prod runs.
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda tier: (
            [
                {
                    "placement": "local",
                    "model": "openai/gpt-oss-120b",
                    "transport": "local",
                },
                {
                    "placement": "cloud",
                    "model": "z-ai/glm-4.7-flash",
                    "transport": "openai_compat",
                },
            ]
            if tier is Tier.SMALL
            else None
        ),
    )
    monkeypatch.delenv("PRECIS_SUMMARIZE_MODEL", raising=False)
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")

    # The draining worker's slot refusal (gr573250): paused + draining, no hold.
    monkeypatch.setattr(
        ls,
        "acquire",
        lambda model: ls.LocalSlot(
            host="maple",
            resource=f"llm:{model}",
            reserved=False,
            paused=True,
            draining=True,
        ),
    )
    # As in the acquire-key test above: a faked serving `acquire` implies a
    # served host, so keep the serving-aware prune from dropping rung 0.
    monkeypatch.setattr(ls, "served_locally", lambda model: True)

    out = route(LlmRequest(tier=Tier.SMALL, prompt="classify me"))

    assert out.paused is True
    # The result + message name the resource the slot was acquired for — the
    # rung's served id — never the "summarizer" alias resolution produced.
    assert out.model == "openai/gpt-oss-120b"
    assert out.error == (
        "worker draining — no local slot for openai/gpt-oss-120b; backing off"
    )


def test_dispatch_big_oss_model_routes_to_tools_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tool-using BIG request with an OSS model runs the tools loop."""
    seen: dict[str, object] = {}

    def fake_tools(req: LlmRequest, model: str) -> LlmResult:
        seen["model"] = model
        seen["tier"] = req.tier
        return LlmResult(
            text="looped", cost_usd=None, turns_used=2, model=model, tier=req.tier
        )

    monkeypatch.setattr(router, "_dispatch_openai_tools", fake_tools)
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("PRECIS_MODEL_SONNET", "qwen-test")

    out = route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True))

    assert out.text == "looped"
    assert out.turns_used == 2
    assert seen["model"] == "qwen-test"  # resolved from the tier table


def test_run_oss_tool_loop_honors_local_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """A local-serving slot's endpoint routes the OSS tools loop to that
    llama-swap URL with an authless dummy key — the served-model per-host
    flip, winning over PRECIS_LLM_BASE_URL + the vault key."""
    from precis.utils.llm.router import run_oss_tool_loop

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(
            self,
            *,
            url: str,
            api_key: str,
            model: str,
            timeout: float,
            temperature: float | None = None,
            max_tokens: int | None = None,
            extra_body: dict[str, object] | None = None,
            stream: bool = False,
            idle_timeout: float = 120.0,
            abort_check: object = None,
            limiter_row: str | None = None,
        ) -> None:
            seen["url"] = url
            seen["api_key"] = api_key
            seen["model"] = model
            seen["temperature"] = temperature
            seen["extra_body"] = extra_body
            seen["stream"] = stream

    monkeypatch.setattr("precis.utils.llm.openai_tools.ToolChatClient", FakeClient)
    monkeypatch.setattr(
        "precis.utils.llm.openai_tools.run_tool_loop", lambda *a, **k: object()
    )
    monkeypatch.setattr("precis.utils.llm.precis_tools.precis_tool_specs", lambda: [])
    monkeypatch.setattr("precis.utils.llm.precis_tools.runtime_executor", lambda: None)
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "http://hosted-oss:9999/v1")

    run_oss_tool_loop(
        prompt="think hard",
        model="qwen3-235b-thinking-2507-ud-q3_k_xl",
        local_url="http://127.0.0.1:11444/v1",
    )

    assert seen["url"] == "http://127.0.0.1:11444/v1"  # local wins over the hosted base
    assert seen["api_key"] == "dummy"  # authless loopback, not the vault key
    assert seen["model"] == "qwen3-235b-thinking-2507-ud-q3_k_xl"
    assert seen["temperature"] is None  # not passed in ⇒ provider default
    # A local endpoint never gets the (unconfirmed) no-thinking directive —
    # see the NOTE in _dispatch_local / run_oss_tool_loop — but it DOES get
    # cache_prompt=false: llama-server's prompt cache served corrupted KV
    # state for big prompts (2026-08-12 quest-tick incident).
    assert seen["extra_body"] == {"cache_prompt": False}
    assert seen["stream"] is False  # streaming is opt-in per request


def test_run_oss_tool_loop_hosted_thinking_off_disables_reasoning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A *hosted* (no ``local_url``) OSS tools-loop call with thinking off
    gets the confirmed OpenRouter ``reasoning.enabled: false`` directive plus
    the resolved temperature — the BIG-tier path's hosted leg."""
    import precis.secrets as secrets
    from precis.utils.llm.router import run_oss_tool_loop

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(
            self,
            *,
            url: str,
            api_key: str,
            model: str,
            timeout: float,
            temperature: float | None = None,
            max_tokens: int | None = None,
            extra_body: dict[str, object] | None = None,
            stream: bool = False,
            idle_timeout: float = 120.0,
            abort_check: object = None,
            limiter_row: str | None = None,
        ) -> None:
            seen["temperature"] = temperature
            seen["extra_body"] = extra_body

    monkeypatch.setattr("precis.utils.llm.openai_tools.ToolChatClient", FakeClient)
    monkeypatch.setattr(
        "precis.utils.llm.openai_tools.run_tool_loop", lambda *a, **k: object()
    )
    monkeypatch.setattr("precis.utils.llm.precis_tools.precis_tool_specs", lambda: [])
    monkeypatch.setattr("precis.utils.llm.precis_tools.runtime_executor", lambda: None)
    monkeypatch.setattr(secrets, "get_secret", lambda name, **kw: "sk-vault-key")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")

    run_oss_tool_loop(prompt="x", model="m", temperature=0.0, thinking=False)

    assert seen["temperature"] == 0.0
    extra_body = seen["extra_body"]
    assert isinstance(extra_body, dict)
    assert extra_body["reasoning"] == {"enabled": False}


def test_openai_tools_threads_tool_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """The OPENAI_TOOLS transport threads the loop's definitive tool-call count
    into LlmResult.tool_calls — so the review seam's empty-result assertion works
    on the OSS tools loop. A zero count must stay zero so reviewers can
    detect an empty pass."""
    from precis.utils.llm.openai_tools import AgentLoopResult
    from precis.utils.llm.router import LlmRequest, Tier, _dispatch_openai_tools

    monkeypatch.setattr(
        "precis.utils.llm.router.run_oss_tool_loop",
        lambda **k: AgentLoopResult(
            final_text="",
            turns_used=1,
            tool_calls_made=0,
            total_tokens=None,
            stop_reason="stop",
        ),
    )
    empty = _dispatch_openai_tools(
        LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True), "m"
    )
    assert empty.tool_calls == 0  # definitive zero, NOT None

    monkeypatch.setattr(
        "precis.utils.llm.router.run_oss_tool_loop",
        lambda **k: AgentLoopResult(
            final_text="did stuff",
            turns_used=3,
            tool_calls_made=4,
            total_tokens=None,
            stop_reason="stop",
        ),
    )
    acted = _dispatch_openai_tools(
        LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True), "m"
    )
    assert acted.tool_calls == 4


def test_openai_tools_binds_overlay_tick_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``env_overlay``'s run-context keys bind the per-tick ContextVar for
    the in-process loop's span — the spawned-claude path's env back-doors
    have no subprocess here, so without this ``tool_calls.agentlog_id``/
    ``source`` stay NULL for every in-proc agent run."""
    from precis.utils import inproc_context
    from precis.utils.llm.openai_tools import AgentLoopResult
    from precis.utils.llm.router import LlmRequest, Tier, _dispatch_openai_tools

    seen: list[inproc_context.TickContext | None] = []

    def fake_loop(**k: Any) -> AgentLoopResult:
        seen.append(inproc_context.current())
        return AgentLoopResult(
            final_text="",
            turns_used=1,
            tool_calls_made=0,
            total_tokens=None,
            stop_reason="stop",
        )

    monkeypatch.setattr("precis.utils.llm.router.run_oss_tool_loop", fake_loop)
    _dispatch_openai_tools(
        LlmRequest(
            tier=Tier.BIG,
            prompt="x",
            tools_needed=True,
            env_overlay={
                "PRECIS_CURRENT_AGENTLOG": "4242",
                "PRECIS_CURRENT_TODO": "77",
                "PRECIS_CURRENT_MODEL": "sonnet",
                "PRECIS_WORKSPACE": "projects/x",
                "PRECIS_KINDS_DISABLED": "tex:write into the bound draft,md",
            },
        ),
        "m",
    )
    ctx = seen.pop()
    assert ctx is not None
    assert ctx.agentlog_id == 4242
    assert ctx.parent_todo == 77
    assert ctx.model == "sonnet"
    assert ctx.workspace == "projects/x"
    assert dict(ctx.disabled_kinds) == {
        "tex": "write into the bound draft",
        "md": "disabled for this run",
    }
    # The binding resets on exit — the ambient context stands after.
    assert inproc_context.current() is None

    # An overlay with no recognized key binds nothing.
    _dispatch_openai_tools(
        LlmRequest(
            tier=Tier.BIG, prompt="x", tools_needed=True, env_overlay={"FOO": "1"}
        ),
        "m",
    )
    assert seen.pop() is None

    # An omitted overlay key inherits the ambient in-process context —
    # env-overlay semantics (``proc_env.update``) applied to the ContextVar.
    ambient = inproc_context.TickContext(parent_todo=9, model="haiku")
    with inproc_context.tick_context(ambient):
        _dispatch_openai_tools(
            LlmRequest(
                tier=Tier.BIG,
                prompt="x",
                tools_needed=True,
                env_overlay={"PRECIS_CURRENT_AGENTLOG": "55"},
            ),
            "m",
        )
    merged = seen.pop()
    assert merged is not None
    assert merged.agentlog_id == 55  # overlay wins its key
    assert merged.parent_todo == 9  # ambient keeps the rest
    assert merged.model == "haiku"


def test_openai_tools_threads_loop_paused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop's own unavailability classification (set where the exception
    is actually caught, inside `run_tool_loop`) rides through to
    `LlmResult.paused` — capability tiers + placement chains"""
    from precis.utils.llm.openai_tools import AgentLoopResult
    from precis.utils.llm.router import LlmRequest, Tier, _dispatch_openai_tools

    monkeypatch.setattr(
        "precis.utils.llm.router.run_oss_tool_loop",
        lambda **k: AgentLoopResult(
            final_text="",
            turns_used=0,
            tool_calls_made=0,
            total_tokens=None,
            stop_reason="error",
            error="timed out after 120.0s",
            paused=True,
        ),
    )
    out = _dispatch_openai_tools(
        LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True), "m"
    )
    assert out.paused is True
    assert out.error == "timed out after 120.0s"


def test_openai_tools_threads_loop_timed_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """…and its wall-clock-timeout refinement rides through to
    ``LlmResult.timed_out``, so a caller with a bounded give-up budget (the
    quest_tick coordinator) can tell "wait for the window" from "this rung ran
    out of clock and will again" without parsing the error string."""
    from precis.utils.llm.openai_tools import AgentLoopResult
    from precis.utils.llm.router import LlmRequest, Tier, _dispatch_openai_tools

    monkeypatch.setattr(
        "precis.utils.llm.router.run_oss_tool_loop",
        lambda **k: AgentLoopResult(
            final_text="33k chars of partial reasoning",
            turns_used=0,
            tool_calls_made=0,
            total_tokens=None,
            stop_reason="error",
            error="streamed completion exceeded the 900s hard ceiling",
            paused=True,
            timed_out=True,
        ),
    )
    out = _dispatch_openai_tools(
        LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True), "m"
    )
    assert out.paused is True and out.timed_out is True

    # A non-timeout unavailability (a drain, a 429) stays paused-but-not-timed-
    # out — it clears on its own, so the retry really is free.
    monkeypatch.setattr(
        "precis.utils.llm.router.run_oss_tool_loop",
        lambda **k: AgentLoopResult(
            final_text="",
            turns_used=0,
            tool_calls_made=0,
            total_tokens=None,
            stop_reason="error",
            error="worker draining: agent loop aborted before next turn",
            paused=True,
        ),
    )
    drained = _dispatch_openai_tools(
        LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True), "m"
    )
    assert drained.paused is True and drained.timed_out is False


def test_openai_tools_threads_max_tokens_to_the_wire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``LlmRequest.max_tokens`` reaches the OPENAI_TOOLS wire payload —
    ``LlmRequest`` → ``_dispatch_openai_tools`` → ``run_oss_tool_loop`` →
    ``ToolChatClient``. Structurally unreachable before 2026-08-13 (the loop
    took no such parameter, so the client's cap was always ``None``), which is
    why a verbose rung generated unbounded until the wall ceiling killed the
    whole turn."""

    import precis.secrets as secrets
    from precis.utils.llm import openai_tools as ot
    from precis.utils.llm.router import LlmRequest, Tier, _dispatch_openai_tools

    sent: list[dict[str, Any]] = []

    class _CapturingTransport:
        def post_json(
            self,
            url: str,
            payload: dict[str, Any],
            *,
            headers: dict[str, str],
            timeout: float,
        ) -> dict[str, Any]:
            sent.append(payload)
            return {
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 5},
            }

    real_client = ot.ToolChatClient
    monkeypatch.setattr(
        ot,
        "ToolChatClient",
        lambda **kw: real_client(transport=_CapturingTransport(), **kw),
    )
    monkeypatch.setattr("precis.utils.llm.precis_tools.precis_tool_specs", lambda: [])
    monkeypatch.setattr(
        "precis.utils.llm.precis_tools.runtime_executor", lambda: lambda n, a: ""
    )
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "http://oss:9999/v1")
    monkeypatch.setattr(secrets, "get_secret", lambda name, **kw: "sk-vault-key")

    _dispatch_openai_tools(
        LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True, max_tokens=4096), "m"
    )
    assert sent[-1]["max_tokens"] == 4096

    # ``None`` (the default) leaves the payload exactly as it was before the
    # knob became reachable — nobody gets a cap they didn't ask for.
    _dispatch_openai_tools(
        LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True), "m"
    )
    assert "max_tokens" not in sent[-1]


# ── Part 2: openai_tools cost capture (un-blind the budget breaker) ────
# ``glm-fleet-flip-safety`` (git-only) Part 2 — the 14 "successful"
# openai_tools rows that all logged cost_usd=None.


def test_openai_tools_reads_loop_cost_usd(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop's own summed ``usage.cost`` (OpenRouter) reaches
    LlmResult.cost_usd — no longer hardcoded None (acceptance criterion 2)."""
    from precis.utils.llm.openai_tools import AgentLoopResult
    from precis.utils.llm.router import LlmRequest, Tier, _dispatch_openai_tools

    monkeypatch.setattr(
        "precis.utils.llm.router.run_oss_tool_loop",
        lambda **k: AgentLoopResult(
            final_text="ok",
            turns_used=2,
            tool_calls_made=1,
            total_tokens=500,
            stop_reason="stop",
            cost_usd=0.0137,
        ),
    )
    out = _dispatch_openai_tools(
        LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True), "m"
    )
    assert out.cost_usd == pytest.approx(0.0137)


def test_openai_tools_falls_back_to_token_pricing_when_cost_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No ``usage.cost`` on any turn (a backend that reports tokens but not
    dollars) still yields a priced estimate via the same catalog
    ``cost_from_tokens`` fallback ``result_from_openai`` uses — not a silent
    ``None`` that blinds the breaker."""
    from precis.utils.llm.openai_tools import AgentLoopResult
    from precis.utils.llm.router import LlmRequest, Tier, _dispatch_openai_tools

    monkeypatch.setattr(
        "precis.utils.llm.router.run_oss_tool_loop",
        lambda **k: AgentLoopResult(
            final_text="ok",
            turns_used=1,
            tool_calls_made=0,
            total_tokens=1_000_000,
            stop_reason="stop",
            cost_usd=None,
        ),
    )
    out = _dispatch_openai_tools(
        LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True),
        "deepseek-ai/DeepSeek-V3",  # a priced id in budget.pricing.PRICE_TABLE
    )
    assert out.cost_usd is not None
    assert out.cost_usd > 0


def test_openai_tools_unknown_model_and_no_cost_stays_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No cost reported AND the model isn't in the pricing table → cost_usd
    stays None (priced as free/unknown), not a fabricated number."""
    from precis.utils.llm.openai_tools import AgentLoopResult
    from precis.utils.llm.router import LlmRequest, Tier, _dispatch_openai_tools

    monkeypatch.setattr(
        "precis.utils.llm.router.run_oss_tool_loop",
        lambda **k: AgentLoopResult(
            final_text="ok",
            turns_used=1,
            tool_calls_made=0,
            total_tokens=1000,
            stop_reason="stop",
            cost_usd=None,
        ),
    )
    out = _dispatch_openai_tools(
        LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True), "qwen-heavy"
    )
    assert out.cost_usd is None


def test_dispatch_openai_tools_cost_reaches_route_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full route() through the OPENAI_TOOLS transport writes the loop's
    cost into the route-log's LlmCallRecord.cost_usd — un-blinding the budget
    breaker end to end (acceptance criterion 2)."""
    from precis import route_log
    from precis.utils.llm.openai_tools import AgentLoopResult

    monkeypatch.setattr(
        "precis.utils.llm.router.run_oss_tool_loop",
        lambda **k: AgentLoopResult(
            final_text="ok",
            turns_used=1,
            tool_calls_made=1,
            total_tokens=200,
            stop_reason="stop",
            cost_usd=0.0055,
        ),
    )
    monkeypatch.setattr(route_log, "enabled", lambda: True)
    recorded: list[route_log.LlmCallRecord] = []
    monkeypatch.setattr(route_log, "record_call", lambda rec: recorded.append(rec))
    monkeypatch.setenv("PRECIS_MODEL_SONNET", "qwen-test")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")

    route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True))

    assert len(recorded) == 1
    assert recorded[0].cost_usd == pytest.approx(0.0055)


def test_dispatch_client_routes_through_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DispatchClient.complete folds a local completion through route,
    threading model + max_tokens, and returns a result carrying text +
    total_tokens (the summarize/classify/glossary passes' contract)."""
    import precis.utils.llm.local_client as summ
    from precis.utils.llm.router import DispatchClient

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            seen["model"] = getattr(config, "model", None)
            seen["max_tokens"] = getattr(config, "max_tokens", None)

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            seen["messages"] = messages
            return _FakeOpenAI(text="gloss out", total_tokens=99)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.delenv("PRECIS_SUMMARIZE_MODEL", raising=False)
    monkeypatch.delenv("PRECIS_SUMMARIZE_MAX_TOKENS", raising=False)
    monkeypatch.delenv("PRECIS_SUMMARIZE_LLM_URL", raising=False)

    client = DispatchClient(
        tier=Tier.SMALL, model="summarizer", max_tokens=2000, source="glossary"
    )
    msgs = [{"role": "user", "content": "define terms"}]
    out = client.complete(msgs)

    assert out.text == "gloss out"
    assert out.total_tokens == 99  # accounting preserved through route
    assert seen["model"] == "glm-4.7-flash"
    assert seen["max_tokens"] == 2000
    assert seen["messages"] == msgs


def test_dispatch_client_threads_thinking_and_temperature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DispatchClient's thinking/temperature fields reach the LlmRequest
    route resolves, same as max_tokens (gen-param passthrough)."""
    import precis.utils.llm.local_client as summ
    from precis.utils.llm.router import DispatchClient

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            seen["temperature"] = getattr(config, "temperature", "MISSING")

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            return _FakeOpenAI(text="x", total_tokens=1)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)

    # Explicit pin wins over the SMALL tier default of 0.0.
    client = DispatchClient(tier=Tier.SMALL, temperature=0.6)
    client.complete([{"role": "user", "content": "x"}])
    assert seen["temperature"] == 0.6

    # Bare client (defaults) ⇒ the tier default, unchanged from today.
    bare = DispatchClient(tier=Tier.SMALL)
    bare.complete([{"role": "user", "content": "x"}])
    assert seen["temperature"] == 0.0


def test_dispatch_client_cloud_tier_splits_messages_to_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DispatchClient on a cloud tier (``tools_needed=True``) folds a
    ``.complete(messages)`` call through ``claude_agent`` — the router-migrated
    shape the four former direct-``LlmClient`` cast passes (``reading/flashcards``,
    ``workers/briefing``, ``reading/meditation``, ``reading/briefing_cast``) now
    share. ``messages`` (an OpenAI-shaped ``[system, user]`` pair) is split into
    ``system_prompt`` + ``prompt`` — the shape ``claude_agent`` actually reads —
    and ``model``/``tier``/``source`` thread through unchanged.

    ``source`` here is a made-up, non-registered tag: a *registered* operation
    (e.g. the real ``"meditation"``) has its model owned by the operations
    registry (``utils/llm/operations.py``), which would clobber the explicit
    ``model=`` pin this test asserts — see ``test_llm_operations.py`` for that
    precedence."""
    from precis.utils.llm.router import DispatchClient

    seen: dict[str, object] = {}

    def fake_agent(prompt: str, **kwargs: object) -> AgentResult:
        seen["prompt"] = prompt
        seen["system_prompt"] = kwargs.get("system_prompt")
        seen["model"] = kwargs.get("model")
        seen["mcp_config"] = kwargs.get("mcp_config")
        return AgentResult(
            final_text="a lovely nidra", cost_usd=0.5, duration_s=2.0, turns_used=1
        )

    monkeypatch.setattr(router, "call_claude_agent", fake_agent)

    client = DispatchClient(
        tier=Tier.FRONTIER,
        model="claude-opus-5-5",
        tools_needed=True,
        source="cloud_tier_test",
        log_call=True,
    )
    msgs = [
        {"role": "system", "content": "You are a calm narrator."},
        {"role": "user", "content": "Walk these ideas: gravity, entropy."},
    ]
    out = client.complete(msgs)

    assert out.text == "a lovely nidra"
    assert seen["prompt"] == "Walk these ideas: gravity, entropy."
    assert seen["system_prompt"] == "You are a calm narrator."
    assert seen["model"] == "claude-opus-5-5"
    assert seen["mcp_config"] is None  # no tools advertised — text-only agent wrapper


def test_dispatch_client_cloud_tier_raises_dispatch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cloud-tier route failure raises :class:`DispatchError` (a
    ``RuntimeError`` subclass) — same "the pass marks the item failed" contract
    as the local tier, but distinguishable so a caller's retry policy can treat
    a router-level failure differently from an unrelated ``RuntimeError``."""
    from precis.utils.claude_agent import ClaudeAgentError
    from precis.utils.llm.router import DispatchClient, DispatchError

    def boom(prompt: str, **kwargs: object) -> AgentResult:
        raise ClaudeAgentError("claude -p (agent) exited 1: kaboom", returncode=1)

    monkeypatch.setattr(router, "call_claude_agent", boom)

    client = DispatchClient(tier=Tier.FRONTIER, tools_needed=True, source="cast")
    with pytest.raises(DispatchError, match="kaboom"):
        client.complete([{"role": "user", "content": "x"}])


def test_dispatch_client_raises_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A route error (transport failure / breaker pause) surfaces as a raise,
    so the pass marks the item failed + retries — the raw-client contract."""
    import precis.utils.llm.local_client as summ
    from precis.utils.llm.router import DispatchClient

    class BoomClient:
        def __init__(self, config: object) -> None:
            pass

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            raise RuntimeError("proxy down")

    monkeypatch.setattr(summ, "LlmClient", BoomClient)

    client = DispatchClient(tier=Tier.SMALL, model="summarizer")
    with pytest.raises(RuntimeError, match="proxy down"):
        client.complete([{"role": "user", "content": "x"}])


def test_dispatch_client_threads_extra_args_to_claude_p(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``DispatchClient.extra_args`` reaches the ``claude -p`` wire —
    card_describe pins ``--max-turns 1`` through it so the rung stays
    one-shot (gr543828)."""
    from precis.utils.llm.router import DispatchClient

    seen: dict[str, object] = {}

    def fake_p(prompt: str, **kwargs: object) -> ClaudePResult:
        seen["extra_args"] = kwargs.get("extra_args")
        return ClaudePResult(
            data={"ok": True}, raw_stdout='{"ok": true}', cost_usd=0.01
        )

    monkeypatch.setattr(router, "call_claude_p", fake_p)
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [Rung(Transport.CLAUDE_P, model="claude-sonnet-5-5")],
    )

    client = DispatchClient(
        tier=Tier.BIG,
        source="card_describe",
        extra_args=("--max-turns", "1"),
    )
    client.complete([{"role": "user", "content": "describe this"}])

    assert seen["extra_args"] == ("--max-turns", "1")


def test_dispatch_client_error_carries_reason_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A route error's ``reason_class`` rides the ``DispatchError`` so a
    caller can key its retry policy on the class — ``unparseable`` —
    instead of sniffing the message text (gr543828)."""
    from precis.utils.claude_p import ClaudePUnparseableError
    from precis.utils.llm.router import DispatchClient, DispatchError

    def boom(prompt: str, **kwargs: object) -> ClaudePResult:
        raise ClaudePUnparseableError(
            "claude -p returned no parseable JSON block", stdout="prose"
        )

    monkeypatch.setattr(router, "call_claude_p", boom)
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [Rung(Transport.CLAUDE_P, model="claude-sonnet-5-5")],
    )

    client = DispatchClient(tier=Tier.BIG)
    with pytest.raises(DispatchError) as ei:
        client.complete([{"role": "user", "content": "x"}])
    assert ei.value.reason_class == "unparseable"
    # gr545026: the rejected reply and the rung's model ride the error so
    # a caller's tolerant parse can recover without a second dispatch.
    assert ei.value.reply == "prose"
    assert ei.value.model == "claude-sonnet-5-5"


def test_dispatch_log_call_false_skips_route_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """log_call=False (the mechanical batch passes) skips the route-log so a
    corpus-scale backfill doesn't add a row per chunk."""
    import precis.utils.llm.local_client as summ
    from precis import route_log

    class FakeClient:
        def __init__(self, config: object) -> None:
            pass

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            return _FakeOpenAI(text="x", total_tokens=1)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.setattr(route_log, "enabled", lambda: True)
    recorded: list[object] = []
    monkeypatch.setattr(route_log, "record_call", lambda rec: recorded.append(rec))

    route(LlmRequest(tier=Tier.SMALL, prompt="p", log_call=False))
    assert recorded == []  # opted out

    route(LlmRequest(tier=Tier.SMALL, prompt="p"))  # default logs
    assert len(recorded) == 1


def test_dispatch_stamps_the_logged_request_hash_on_the_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``LlmResult.request_hash`` is what ``record_call`` actually logged — and
    ``None`` when logging is off (``log_call=False``), no store is bound, or the
    write returned nothing."""
    import precis.utils.llm.local_client as summ
    from precis import route_log

    class FakeClient:
        def __init__(self, config: object) -> None:
            pass

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            return _FakeOpenAI(text="x", total_tokens=1)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.setattr(route_log, "enabled", lambda: True)
    monkeypatch.setattr(route_log, "record_call", lambda rec: "hash-of-" + rec.source)

    out = route(LlmRequest(tier=Tier.SMALL, prompt="p", source="unit"))
    assert out.request_hash == "hash-of-unit"

    off = route(LlmRequest(tier=Tier.SMALL, prompt="p", log_call=False))
    assert off.request_hash is None

    monkeypatch.setattr(route_log, "record_call", lambda rec: None)
    assert route(LlmRequest(tier=Tier.SMALL, prompt="p")).request_hash is None

    monkeypatch.setattr(route_log, "enabled", lambda: False)
    assert route(LlmRequest(tier=Tier.SMALL, prompt="p")).request_hash is None


def test_dispatch_folds_transport_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from precis.utils.claude_p import ClaudePError

    def boom(prompt: str, **kwargs: object) -> ClaudePResult:
        raise ClaudePError(
            "claude -p exited 1: kaboom", stdout="partial", stderr="", returncode=1
        )

    monkeypatch.setattr(router, "call_claude_p", boom)

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="x"))

    # Error is folded into the normalized result, not raised.
    assert out.error is not None
    assert "kaboom" in out.error
    assert out.text == "partial"  # partial stdout preserved
    assert out.cost_usd is None


# ── unavailability vs. semantic-error classification ────
#
# "A todo that can't run right now waits and retries; it does not park."
# `_is_unavailability` sorts a caught transport exception into `paused=True`
# (skip-and-retry) or a plain `error` (fails outright, no retry) — see
# docs/decisions/0066-capability-tiers-and-placement-chains.md §5a.


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (TimeoutError("timed out"), True),  # == socket.timeout, py>=3.10 alias
        (URLError("connection refused"), True),
        (ConnectionError("connection reset"), True),
        (OSError("some other os error"), True),
        (HTTPError("http://x", 500, "Internal Server Error", Message(), None), True),
        (HTTPError("http://x", 503, "Service Unavailable", Message(), None), True),
        (HTTPError("http://x", 429, "Too Many Requests", Message(), None), True),
        (HTTPError("http://x", 400, "Bad Request", Message(), None), False),
        (HTTPError("http://x", 401, "Unauthorized", Message(), None), False),
        (HTTPError("http://x", 403, "Forbidden", Message(), None), False),
        (HTTPError("http://x", 422, "Unprocessable Entity", Message(), None), False),
        (RuntimeError("summarizer returned no completion"), False),
        (ValueError("not a transport error at all"), False),
    ],
)
def test_is_unavailability_table(exc: BaseException, expected: bool) -> None:
    assert router._is_unavailability(exc) is expected


def test_error_result_claude_timeout_is_paused() -> None:
    """A claude wall-clock timeout → paused (retry), so a claude-only rung
    (e.g. FRONTIER, no local fallback) waits rather than parking the todo. A non-timeout ClaudeProcessError stays a semantic error."""
    from precis.utils._claude_subprocess import ClaudeProcessError
    from precis.utils.llm.router import _error_result

    timed = ClaudeProcessError("claude -p timed out after 600s", timed_out=True)
    res = _error_result(timed, model="claude-opus-5-5", tier=Tier.FRONTIER)
    assert res.paused is True
    assert res.error and "timed out" in res.error  # still carries the error

    exited = ClaudeProcessError("claude -p exited 1", returncode=1)
    res2 = _error_result(exited, model="claude-opus-5-5", tier=Tier.FRONTIER)
    assert res2.paused is False


def test_error_result_missing_binary_is_cli_unavailable_not_paused() -> None:
    """gr335087: a missing claude binary is a HOST-configuration defect, not
    a transient one — ``cli_unavailable`` (not ``paused``), carried
    structurally off ``ClaudeProcessError.binary_missing`` so
    :mod:`precis.quest.tick` can fail its loop fast instead of retrying a
    call that can never self-heal on the same host."""
    from precis.utils._claude_subprocess import ClaudeProcessError
    from precis.utils.llm.router import _error_result

    exc = ClaudeProcessError(
        "claude binary not found ('claude'); set PRECIS_CLAUDE_BIN or "
        "install Claude Code",
        binary_missing=True,
    )
    res = _error_result(exc, model="claude-opus-5-5", tier=Tier.FRONTIER)
    assert res.cli_unavailable is True
    assert res.paused is False
    assert res.timed_out is False

    # A plain non-zero exit (model/API error, not a missing binary) is NOT
    # flagged — the structural signal is narrow, never inferred otherwise.
    exited = ClaudeProcessError("claude -p exited 1", returncode=1)
    res2 = _error_result(exited, model="claude-opus-5-5", tier=Tier.FRONTIER)
    assert res2.cli_unavailable is False


def test_error_result_argv_too_long_is_flagged_not_paused() -> None:
    """gr573328: an argv element over the kernel exec limit is a
    deterministic CONFIG defect — ``argv_too_long`` (not ``paused`` and
    not a classified wire/model error), carried structurally off
    ``ClaudeProcessError.argv_too_long`` so the quest coordinator rests
    the loop as ``failure_class="config"`` on the first occurrence."""
    from precis.utils._claude_subprocess import ClaudeProcessError
    from precis.utils.llm.router import _error_result

    exc = ClaudeProcessError(
        "claude -p (agent): argv element 12 exceeds the kernel's "
        "131071-byte exec limit — refusing to spawn a call that can "
        "never run",
        argv_too_long=True,
    )
    res = _error_result(exc, model="claude-opus-4-8", tier=Tier.FRONTIER)
    assert res.argv_too_long is True
    assert res.paused is False
    assert res.timed_out is False
    assert res.cli_unavailable is False
    # A preflight refusal ran no model turn — no stdout text surfaced.
    assert res.text == ""
    # Unclassified — nothing retries a call that can never exec.
    assert res.reason_class is None

    # A plain non-zero exit (model/API error) is NOT flagged — the
    # structural signal is narrow, never inferred otherwise.
    exited = ClaudeProcessError("claude -p exited 1", returncode=1)
    res2 = _error_result(exited, model="claude-opus-4-8", tier=Tier.FRONTIER)
    assert res2.argv_too_long is False


@pytest.mark.parametrize(
    "failure",
    [URLError(ConnectionRefusedError("Connection refused")), TimeoutError("timed out")],
    ids=["refusal", "timeout"],
)
def test_failed_local_endpoint_skips_models_until_recovery(
    monkeypatch: pytest.MonkeyPatch, failure: OSError
) -> None:
    import precis.utils.llm.local_client as summ

    clock = Mock(return_value=100.0)
    monkeypatch.setattr(router.time, "monotonic", clock)
    # The endpoint health mark moved to local_serving (gr622031) — reset it
    # so this test's refusals don't bleed into other tests.
    from precis.utils.llm import local_serving

    monkeypatch.setattr(local_serving, "_endpoint_marks", {})
    requests: list[str] = []
    ledger = Mock()
    monkeypatch.setattr(router, "_record_dispatch", ledger)
    local_url = "http://localhost:8000/v1"
    request = LlmRequest(tier=Tier.SMALL, prompt="p", local_url=local_url)

    class FakeClient:
        def __init__(self, config: summ.LlmConfig) -> None:
            self.config = config

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            requests.append(self.config.model)
            if self.config.url == local_url:
                if self.config.model == "first":
                    raise failure
                if self.config.model == "failed-probe":
                    raise TimeoutError("timed out")
                if self.config.model == "probe":
                    concurrent = router._dispatch_local(request, "concurrent")
                    assert concurrent.local_endpoint_skipped
            return _FakeOpenAI(text="local")

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    cloud = LlmResult(
        text="cloud", cost_usd=0.1, turns_used=None, model="cloud", tier=Tier.SMALL
    )
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_COMPAT, _FakeProv(cloud))
    ladder = router.FailoverProvider(
        [router.Rung(Transport.LOCAL), router.Rung(Transport.OPENAI_COMPAT)]
    )

    assert ladder.run(request, model="first").text == "cloud"
    assert ladder.run(request, model="second").text == "cloud"
    assert requests == ["first"]
    ledger.assert_called_once()
    paused = router._dispatch_local(request, "pinned")
    assert paused.paused and paused.local_endpoint_skipped and paused.retry_at

    other = LlmRequest(
        tier=Tier.SMALL, prompt="p", local_url="http://localhost:8001/v1"
    )
    assert router._dispatch_local(other, "other").text == "local"
    clock.return_value = 130.0
    assert ladder.run(request, model="failed-probe").text == "cloud"
    assert ladder.run(request, model="still-down").text == "cloud"
    clock.return_value = 160.0
    assert ladder.run(request, model="probe").text == "local"
    assert ladder.run(request, model="recovered").text == "local"
    assert requests == ["first", "other", "failed-probe", "probe", "recovered"]


def test_down_local_slot_pauses_with_endpoint_horizon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr622031: ``acquire`` reports every served endpoint marked down → a
    chain with nowhere to escape pauses naming the outage (transport-class,
    retried at the mark's remaining cooldown) instead of the saturation
    wording's 15-minute capacity horizon."""
    from precis.utils.llm import local_serving as ls

    endpoint = "http://203.0.113.9:8080/v1"
    monkeypatch.setattr(ls, "_endpoint_marks", {})
    ls.mark_endpoint_down(endpoint)
    # A single LOCAL rung — no next-rung escape and Transport.LOCAL has no
    # hosted re-point, so the paused slot reaches the terminal gate.
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda tier: (
            [
                {
                    "placement": "local",
                    "model": "openai/gpt-oss-120b",
                    "transport": "local",
                }
            ]
            if tier is Tier.SMALL
            else None
        ),
    )
    monkeypatch.delenv("PRECIS_SUMMARIZE_MODEL", raising=False)
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setattr(
        ls,
        "acquire",
        lambda model: ls.LocalSlot(
            host="maple",
            resource=f"llm:{model}",
            reserved=False,
            paused=True,
            down=True,
            endpoint=endpoint,
        ),
    )
    monkeypatch.setattr(ls, "served_locally", lambda model: True)

    out = route(LlmRequest(tier=Tier.SMALL, prompt="classify me"))

    assert out.paused is True
    assert out.model == "openai/gpt-oss-120b"
    assert out.error == (
        "local serving endpoint for openai/gpt-oss-120b is down "
        "(connection refused or timed out) — backing off"
    )
    assert out.reason_class == "transport"
    assert out.retry_at is not None
    remaining = (out.retry_at - datetime.now(UTC)).total_seconds()
    assert 0 < remaining <= 30.0


def test_openai_tools_local_url_outcome_marks_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The served-endpoint dispatch feeds its outcome into the shared health
    mark (gr622031): a transport-class failure marks the endpoint down, the
    next dispatch skips the wire entirely, and a probe that gets an answer
    clears it."""
    from precis.utils.llm import local_serving
    from precis.utils.llm.openai_tools import AgentLoopResult

    monkeypatch.setattr(local_serving, "_endpoint_marks", {})
    endpoint = "http://localhost:8000/v1"
    request = LlmRequest(tier=Tier.BIG, prompt="p", local_url=endpoint)

    monkeypatch.setattr(
        router,
        "run_oss_tool_loop",
        lambda **kw: AgentLoopResult(
            final_text="",
            turns_used=0,
            tool_calls_made=0,
            total_tokens=None,
            stop_reason="error",
            error="Connection refused",
            paused=True,
        ),
    )
    refused = router._dispatch_openai_tools(request, "m")
    assert refused.error == "Connection refused"
    assert local_serving.endpoint_down(endpoint) is not None

    # While marked, a dispatch consults the mark and never dials.
    dialed: list[object] = []
    monkeypatch.setattr(router, "run_oss_tool_loop", lambda **kw: dialed.append(kw))
    skipped = router._dispatch_openai_tools(request, "m")
    assert skipped.paused and skipped.local_endpoint_skipped
    assert skipped.retry_at is not None
    assert not dialed

    # The mark expired → this call is the recovery probe; its answered
    # result clears the mark so the next acquire reserves again.
    with local_serving._endpoint_lock:
        for key in local_serving._endpoint_marks:
            local_serving._endpoint_marks[key] = 0.0
    monkeypatch.setattr(
        router,
        "run_oss_tool_loop",
        lambda **kw: AgentLoopResult(
            final_text="ok",
            turns_used=1,
            tool_calls_made=0,
            total_tokens=5,
            stop_reason="stop",
        ),
    )
    ok = router._dispatch_openai_tools(request, "m")
    assert ok.text == "ok"
    assert local_serving.endpoint_down(endpoint) is None


def test_openai_tools_partial_timeout_keeps_endpoint_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr622031 review: a streamed hard-wall/idle timeout that already
    produced output is a healthy endpoint on a slow generation — the
    ``timed_out`` result must NOT mark it down, or every model on the
    endpoint skips for the cooldown on ordinary slowness. A timeout that
    returned nothing (connect phase, or a stream dead before its first
    delta) still marks the endpoint down."""
    from precis.utils.llm import local_serving
    from precis.utils.llm.openai_tools import AgentLoopResult

    monkeypatch.setattr(local_serving, "_endpoint_marks", {})
    endpoint = "http://localhost:8000/v1"
    request = LlmRequest(tier=Tier.BIG, prompt="p", local_url=endpoint)
    down = Mock(wraps=local_serving.mark_endpoint_down)
    monkeypatch.setattr(local_serving, "mark_endpoint_down", down)

    monkeypatch.setattr(
        router,
        "run_oss_tool_loop",
        lambda **kw: AgentLoopResult(
            final_text="[partial content — stream aborted before completion]\nhalf",
            turns_used=0,
            tool_calls_made=0,
            total_tokens=120,
            stop_reason="error",
            error="hard ceiling (still generating — partial kept)",
            paused=True,
            timed_out=True,
        ),
    )
    partial = router._dispatch_openai_tools(request, "m")
    assert partial.timed_out and partial.paused and partial.text
    down.assert_not_called()
    assert local_serving.endpoint_down(endpoint) is None

    # The same timeout with no output is a dead wire — mark it and skip.
    monkeypatch.setattr(
        router,
        "run_oss_tool_loop",
        lambda **kw: AgentLoopResult(
            final_text="",
            turns_used=0,
            tool_calls_made=0,
            total_tokens=None,
            stop_reason="error",
            error="timed out after 120.0s",
            paused=True,
            timed_out=True,
        ),
    )
    empty = router._dispatch_openai_tools(request, "m")
    assert empty.timed_out and empty.text == ""
    down.assert_called_once_with(endpoint)
    assert local_serving.endpoint_down(endpoint) is not None


def test_dispatch_local_timeout_is_paused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request timeout on the LOCAL transport is unavailability —
    skip-and-retry, not a hard failure that can park the todo."""
    import precis.utils.llm.local_client as summ

    class FakeClient:
        def __init__(self, config: object) -> None:
            pass

        def complete(
            self, messages: list[dict[str, str]], *, extra_body: object = None
        ) -> _FakeOpenAI:
            raise TimeoutError("timed out after 120.0s")

    monkeypatch.setattr(summ, "LlmClient", FakeClient)

    from precis.utils.llm import local_serving

    monkeypatch.setattr(local_serving, "_endpoint_marks", {})
    out = route(LlmRequest(tier=Tier.SMALL, prompt="p"))

    assert out.paused is True
    assert out.error is not None and "timed out" in out.error


def test_dispatch_local_4xx_is_error_not_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 4xx (non-429) is a genuine semantic failure — it will fail identically
    on retry, so it must NOT be flagged paused."""
    import precis.utils.llm.local_client as summ

    class FakeClient:
        def __init__(self, config: object) -> None:
            pass

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            raise HTTPError("http://x", 400, "Bad Request", Message(), None)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)

    out = route(LlmRequest(tier=Tier.SMALL, prompt="p"))

    assert out.paused is False
    assert out.error is not None and "400" in out.error


def test_dispatch_breaker_trip_is_flagged_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A breaker trip folds into the normalized result with paused=True so a
    # pinned pass can skip (window-scoped pause) rather than record a failure.
    def _boom(*a: object, **kw: object) -> AgentResult:
        raise AssertionError("provider must not run when the breaker trips")

    monkeypatch.setattr(router, "call_claude_agent", _boom)
    monkeypatch.setattr(
        "precis.budget.breaker.gate_tier",
        lambda *a, **kw: "budget: daily cap $20.00 reached ($85.06 spent) — paused",
    )

    out = route(LlmRequest(tier=Tier.FRONTIER, prompt="x", tools_needed=True))

    assert out.paused is True
    assert out.error is not None and "daily cap" in out.error
    assert out.text == ""


def test_dispatch_explicit_model_override(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: dict[str, object] = {}

    def fake_agent(prompt: str, **kwargs: object) -> AgentResult:
        calls["model"] = kwargs.get("model")
        return AgentResult(
            final_text="", cost_usd=None, duration_s=0.0, turns_used=None
        )

    monkeypatch.setattr(router, "call_claude_agent", fake_agent)

    route(
        LlmRequest(
            tier=Tier.FRONTIER,
            prompt="x",
            tools_needed=True,
            model="claude-pinned-override",
        )
    )
    assert calls["model"] == "claude-pinned-override"


# ── OpenAI-compatible model routing ───────────


@pytest.mark.parametrize(
    ("tier", "tools_needed", "expected"),
    [
        # Tool-less cloud diverts to the OpenAI-compatible transport…
        (Tier.MEDIUM, False, Transport.OPENAI_COMPAT),
        (Tier.FRONTIER, False, Transport.OPENAI_COMPAT),
        # …and tool-using cloud diverts to the OSS tools loop.
        (Tier.FRONTIER, True, Transport.OPENAI_TOOLS),
        (Tier.BIG, True, Transport.OPENAI_TOOLS),
        # A hosted SMALL model uses the OpenAI-compatible completion wire.
        (Tier.SMALL, False, Transport.OPENAI_COMPAT),
    ],
)
def test_select_transport_oss_model(
    tier: Tier, tools_needed: bool, expected: Transport
) -> None:
    got = select_transport(tier, tools_needed=tools_needed, model="qwen-test")
    assert got is expected


def test_provider_registry_is_total() -> None:
    # Every Transport (incl. OPENAI_COMPAT) must have a provider row.
    assert set(router._PROVIDERS) == set(Transport)


def test_dispatch_openai_compat(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hosted model and a Claude model use different wires in one process."""
    import precis.secrets as secrets
    import precis.utils.llm.local_client as summ

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            seen["url"] = getattr(config, "url", None)
            seen["api_key"] = getattr(config, "api_key", None)
            seen["model"] = getattr(config, "model", None)

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            seen["messages"] = messages
            return _FakeOpenAI(text="oss out", total_tokens=7)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.setattr(secrets, "get_secret", lambda name, **kw: "sk-vault-key")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("PRECIS_MODEL_HAIKU", "qwen-small")  # OSS id via the tier table

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="judge this"))

    assert out.text == "oss out"
    assert out.cost_usd is None
    assert out.error is None
    assert seen["url"] == "https://openrouter.ai/api/v1"
    assert seen["api_key"] == "sk-vault-key"
    assert seen["model"] == "qwen-small"
    assert seen["messages"] == [{"role": "user", "content": "judge this"}]

    def fake_claude(prompt: str, **kwargs: object) -> ClaudePResult:
        assert kwargs["model"] == "claude-sonnet-test"
        return ClaudePResult(data={"ok": True}, raw_stdout='{"ok": true}', cost_usd=0.0)

    monkeypatch.setattr(router, "call_claude_p", fake_claude)
    monkeypatch.setenv("PRECIS_MODEL_SONNET", "claude-sonnet-test")
    assert route(LlmRequest(tier=Tier.BIG, prompt="x")).error is None

    # An unregistered source can override the tier's default on this call.
    explicit = route(LlmRequest(tier=Tier.BIG, prompt="x", model="qwen-explicit"))
    assert explicit.error is None
    assert seen["model"] == "qwen-explicit"


def _openai_compat_with_body(
    monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]
) -> router.LlmResult:
    """Run _dispatch_openai_compat over a fake HTTP 200 carrying ``body``."""
    import precis.secrets as secrets
    import precis.utils.llm.local_client as summ

    class FakeTransport:
        def post_json(self, *a: Any, **kw: Any) -> dict[str, Any]:
            return body

    real = summ.LlmClient
    monkeypatch.setattr(
        summ, "LlmClient", lambda cfg: real(cfg, transport=FakeTransport())
    )
    monkeypatch.setattr(secrets, "get_secret", lambda name, **kw: "sk")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    return router._dispatch_openai_compat(
        LlmRequest(tier=Tier.MEDIUM, prompt="x"), model="m"
    )


def test_openai_compat_limiter_refusal_is_a_paused_rate_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr507343: the shared limiter refusing a token (``RateLimited`` out of
    the polite transport, before any request) is folded into the normal
    result shape — ``paused`` + ``rate`` with the bucket named — instead of
    escaping ``route()`` raw, so it reaches the route-log and a pinned pass
    defers on it like a breaker pause. Its ``retry_at`` sits past the
    in-process retry budget: the limiter already waited 30 s, re-entering
    the same queue at once is pointless."""
    import precis.secrets as secrets
    import precis.utils.llm.local_client as summ
    from precis.utils.rate_limit import RateLimited

    class RefusingTransport:
        def post_json(self, *a: Any, **kw: Any) -> dict[str, Any]:
            raise RateLimited("host:openrouter.ai")

    real = summ.LlmClient
    monkeypatch.setattr(
        summ, "LlmClient", lambda cfg: real(cfg, transport=RefusingTransport())
    )
    monkeypatch.setattr(secrets, "get_secret", lambda name, **kw: "sk")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    before = datetime.now(UTC)
    out = router._dispatch_openai_compat(
        LlmRequest(tier=Tier.SMALL, prompt="x"), model="m"
    )
    assert out.paused is True
    assert out.reason_class == "rate"
    assert out.error is not None and "host:openrouter.ai" in out.error
    assert out.retry_at is not None
    left = (out.retry_at - before).total_seconds()
    assert router._RETRY_MAX_WAIT_S < left <= 61.0
    assert router._server_retry_hint_s(out) is not None


#: The genuine ``summ.LlmClient``, captured before this file's spend-feed
#: helpers first patch it — a second ``_dispatch_compat_at`` call inside
#: one test would otherwise re-capture the lambda and recurse.
_REAL_LLM_CLIENT: Any = None


def _dispatch_compat_at(
    monkeypatch: pytest.MonkeyPatch,
    body: dict[str, Any],
    base_url: str,
    model: str = "m",
) -> router.LlmResult:
    """Run _dispatch_openai_compat over a fake HTTP 200 at ``base_url`` —
    ``_openai_compat_with_body`` with the host as a parameter."""
    import precis.secrets as secrets
    import precis.utils.llm.local_client as summ

    global _REAL_LLM_CLIENT
    if _REAL_LLM_CLIENT is None:
        _REAL_LLM_CLIENT = summ.LlmClient

    class FakeTransport:
        def post_json(self, *a: Any, **kw: Any) -> dict[str, Any]:
            return body

    monkeypatch.setattr(
        summ,
        "LlmClient",
        lambda cfg: _REAL_LLM_CLIENT(cfg, transport=FakeTransport()),
    )
    monkeypatch.setattr(secrets, "get_secret", lambda name, **kw: "sk")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", base_url)
    return router._dispatch_openai_compat(
        LlmRequest(tier=Tier.MEDIUM, prompt="x"), model=model
    )


def test_openrouter_cost_feeds_credits_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """td572038: a priced call to an openrouter.ai host (or a subdomain)
    meters its reported dollar cost into ``llm:openrouter:credits`` —
    cumulative spend, no limit, no reset."""
    from precis.budget import meter
    from precis.utils.llm import accounts

    fed: list[tuple[Any, str, float]] = []

    def feed(store: Any, key: str, amount: float, **kw: Any) -> bool:
        fed.append((store, key, amount))
        return True

    monkeypatch.setattr(accounts, "add_pool_usage", feed)
    bound = object()
    monkeypatch.setattr(meter, "active_store", lambda: bound)
    body = {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"cost": 0.0042, "total_tokens": 9},
    }

    for base_url in (
        "https://openrouter.ai/api/v1",
        "https://eu.openrouter.ai/api/v1",
    ):
        out = _dispatch_compat_at(monkeypatch, body, base_url)
        assert out.cost_usd == pytest.approx(0.0042)

    assert fed == [
        (bound, "llm:openrouter:credits", 0.0042),
        (bound, "llm:openrouter:credits", 0.0042),
    ]


def test_other_host_and_free_calls_feed_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The feed is provider-reported OpenRouter spend only: a different
    host never meters, and a call whose wire response omitted
    ``usage.cost`` meters nothing — even when the price table produces a
    ``cost_usd`` estimate (an estimate is not spend)."""
    from precis.budget import meter
    from precis.utils.llm import accounts

    fed: list[Any] = []

    def feed(*a: Any, **kw: Any) -> bool:
        fed.append(a)
        return True

    monkeypatch.setattr(accounts, "add_pool_usage", feed)
    monkeypatch.setattr(meter, "active_store", lambda: object())

    priced = {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"cost": 0.01, "total_tokens": 9},
    }
    free = {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"total_tokens": 9},
    }
    for base_url, body in (
        ("https://api.deepinfra.com/v1", priced),
        ("https://openrouter.ai/api/v1", free),
        ("https://openrouter.ai.evil.example/v1", priced),
    ):
        out = _dispatch_compat_at(monkeypatch, body, base_url)
        assert out.error is None

    # Priced-table model, token split reported, NO usage.cost: the
    # result carries a real cost_usd estimate yet feeds nothing.
    estimated = _dispatch_compat_at(
        monkeypatch,
        {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {
                "total_tokens": 1_000_000,
                "prompt_tokens": 1_000_000,
                "completion_tokens": 0,
            },
        },
        "https://openrouter.ai/api/v1",
        model="Qwen/Qwen2.5-72B-Instruct",
    )
    assert estimated.cost_usd == pytest.approx(0.23)
    assert fed == []


def test_run_with_retry_does_not_requeue_a_limiter_refusal_in_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SMALL-lane in-process retry re-runs ``rate`` failures — but a
    limiter refusal's retry hint lies beyond the retry budget, so the
    provider runs exactly once and the refusal surfaces for the caller."""
    from precis.utils.rate_limit import RateLimited

    calls: list[str] = []

    class Refusing:
        def run(self, req: LlmRequest, *, model: str) -> router.LlmResult:
            calls.append(model)
            return router._limiter_refused(req, model, RateLimited("host:x"))

    monkeypatch.setattr(router, "_retry_sleep", lambda s: None)
    out, _attempt_ms = router._run_with_retry(
        Refusing(),
        LlmRequest(tier=Tier.SMALL, prompt="x"),
        model="m",
        transport=Transport.OPENAI_COMPAT,
    )
    assert calls == ["m"]
    assert out.paused is True and out.reason_class == "rate"


def test_openai_compat_empty_completion_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr464672: HTTP 200 + empty content + no tool calls => error set (the
    llm_call_log row writes ``errored = result.error is not None``)."""
    out = _openai_compat_with_body(
        monkeypatch,
        {"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]},
    )
    assert out.error == "empty completion (finish_reason=stop)"


@pytest.mark.parametrize("finish_reason", ["length", "max_tokens", "stop", None])
def test_openai_completion_stop_reaches_route_log(
    monkeypatch: pytest.MonkeyPatch, finish_reason: str | None
) -> None:
    """Keep cap evidence even when the trailing JSON parser recovers an atom."""
    recorded = _capture_route_log(monkeypatch)
    text = '{"claims": [{"claim": "first"}, {"claim": "cut'
    out = _openai_compat_with_body(
        monkeypatch,
        {"choices": [{"message": {"content": text}, "finish_reason": finish_reason}]},
    )
    assert out.stop_reason == finish_reason
    assert out.data == {"claim": "first"}
    router.record_dispatch(
        LlmRequest(tier=Tier.SMALL, source="taproot:extract", max_tokens=1536),
        out,
        transport=Transport.OPENAI_COMPAT,
        duration_ms=1,
    )
    assert len(recorded) == 1
    assert recorded[0].features["stop_reason"] == finish_reason
    assert recorded[0].features["truncated"] is (
        finish_reason in {"length", "max_tokens"}
    )
    assert recorded[0].features["max_tokens"] == 1536


def test_openai_compat_empty_completion_length_still_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _openai_compat_with_body(
        monkeypatch,
        {"choices": [{"message": {"content": None}, "finish_reason": "length"}]},
    )
    assert out.error == "empty completion (finish_reason=length)"


def test_openai_compat_empty_content_with_tool_calls_is_not_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _openai_compat_with_body(
        monkeypatch,
        {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [{"id": "1", "type": "function"}],
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        },
    )
    assert out.error is None


def test_dispatch_openai_compat_thinking_off_disables_reasoning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SMALL's thinking-off tier default reaches the wire as OpenRouter's
    documented ``reasoning.enabled: false`` switch, plus temperature 0.0 —
    the confirmed half of the capability tiers + placement chains no-thinking directive."""
    import precis.secrets as secrets
    import precis.utils.llm.local_client as summ

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            seen["temperature"] = getattr(config, "temperature", "MISSING")

        def complete(
            self, messages: list[dict[str, str]], *, extra_body: dict | None = None
        ) -> _FakeOpenAI:
            seen["extra_body"] = extra_body
            return _FakeOpenAI(text="ok", total_tokens=1)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.setattr(secrets, "get_secret", lambda name, **kw: "sk-vault-key")
    monkeypatch.setenv("PRECIS_SUMMARIZE_MODEL", "qwen-test")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")

    out = route(LlmRequest(tier=Tier.SMALL, prompt="classify this"))

    assert out.error is None
    assert seen["temperature"] == 0.0
    extra_body = seen["extra_body"]
    assert isinstance(extra_body, dict)
    assert extra_body["reasoning"] == {"enabled": False}


def test_dispatch_openai_compat_thinking_on_omits_reasoning_disable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MEDIUM (thinking-on by tier default) sends no ``reasoning`` block and
    no ``temperature`` (the provider's own default — the field is omitted,
    not pinned to 0)."""
    import precis.secrets as secrets
    import precis.utils.llm.local_client as summ

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            seen["temperature"] = getattr(config, "temperature", "MISSING")

        def complete(
            self, messages: list[dict[str, str]], *, extra_body: dict | None = None
        ) -> _FakeOpenAI:
            seen["extra_body"] = extra_body
            return _FakeOpenAI(text="ok", total_tokens=1)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.setattr(secrets, "get_secret", lambda name, **kw: "sk-vault-key")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("PRECIS_MODEL_HAIKU", "qwen-small")

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="judge this"))

    assert out.error is None
    assert seen["temperature"] is None  # omitted — provider default
    assert seen.get("extra_body") is None  # {} → no extra_body kwarg passed at all


def test_dispatch_openai_compat_explicit_thinking_false_overrides_big_tier_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit LlmRequest.thinking=False wins over BIG's thinking-on
    tier default, reaching the wire as the same reasoning-disabled block."""
    import precis.secrets as secrets
    import precis.utils.llm.local_client as summ

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            pass

        def complete(
            self, messages: list[dict[str, str]], *, extra_body: dict | None = None
        ) -> _FakeOpenAI:
            seen["extra_body"] = extra_body
            return _FakeOpenAI(text="ok", total_tokens=1)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.setattr(secrets, "get_secret", lambda name, **kw: "sk-vault-key")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("PRECIS_MODEL_SONNET", "qwen-mid")

    out = route(LlmRequest(tier=Tier.BIG, prompt="x", thinking=False))

    assert out.error is None
    extra_body = seen["extra_body"]
    assert isinstance(extra_body, dict)
    assert extra_body["reasoning"] == {"enabled": False}


def test_claude_model_runs_without_openai_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Claude ID runs without an OpenAI endpoint."""
    calls: dict[str, object] = {}

    def fake_p(prompt: str, **kwargs: object) -> ClaudePResult:
        calls["model"] = kwargs.get("model")
        return ClaudePResult(data={"ok": True}, raw_stdout='{"ok": true}', cost_usd=0.0)

    monkeypatch.setattr(router, "call_claude_p", fake_p)
    monkeypatch.delenv("PRECIS_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("PRECIS_MODEL_HAIKU", raising=False)

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="x"))

    assert out.text == '{"ok": true}'  # claude_p ran, not the OSS path
    assert calls["model"] == "claude-haiku-5-5"


# ── _dispatch_openai_compat: PRECIS_LLM_BASE_URL validation (gr259631) ──
#
# The chain parser checks explicit hosted completion rungs. This covers the
# transport's own defense: even reached with an unset/malformed base url (a
# rung built any other way — a future call site, a test double), it must
# fail with a named config error instead of letting `LlmConfig.url` become a
# bare path and blow up urlopen with "unknown url type: '/chat/completions'"
# — 40k ERROR log lines from one misconfigured host, prod.


@pytest.mark.parametrize("bad_base_url", ["", "not-a-url", "/v1"])
def test_dispatch_openai_compat_missing_base_url_returns_config_error(
    bad_base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if bad_base_url:
        monkeypatch.setenv("PRECIS_LLM_BASE_URL", bad_base_url)
    else:
        monkeypatch.delenv("PRECIS_LLM_BASE_URL", raising=False)

    out = router._dispatch_openai_compat(
        LlmRequest(tier=Tier.MEDIUM, prompt="x"), model="m"
    )

    assert out.error is not None
    assert "PRECIS_LLM_BASE_URL" in out.error
    assert "unknown url type" not in out.error
    assert out.paused is False  # a config error, not a retryable outage
    assert out.text == ""


def test_dispatch_openai_compat_valid_base_url_still_dispatches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The validation is a pure guard — a well-formed base url reaches the
    client unchanged (no regression on the working path)."""
    import precis.secrets as secrets
    import precis.utils.llm.local_client as summ

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            seen["url"] = getattr(config, "url", None)

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            return _FakeOpenAI(text="ok", total_tokens=3)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.setattr(secrets, "get_secret", lambda name, **kw: "sk-vault-key")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")

    out = router._dispatch_openai_compat(
        LlmRequest(tier=Tier.MEDIUM, prompt="x"), model="m"
    )

    assert out.error is None
    assert out.text == "ok"
    assert seen["url"] == "https://openrouter.ai/api/v1"


def test_dispatch_frontier_oss_model_routes_to_tools_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tool-using FRONTIER request with an OSS model runs the tools loop."""
    called: dict[str, object] = {}

    def fake_tools(req: LlmRequest, model: str) -> LlmResult:
        called["ran"] = True
        called["model"] = model
        return LlmResult(
            text="ok", cost_usd=None, turns_used=1, model=model, tier=req.tier
        )

    monkeypatch.setattr(router, "_dispatch_openai_tools", fake_tools)
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("PRECIS_MODEL_OPUS", "deepseek-v3")

    out = route(LlmRequest(tier=Tier.FRONTIER, prompt="x", tools_needed=True))
    assert called.get("ran") is True
    assert called["model"] == "deepseek-v3"
    assert out.text == "ok"


def test_dispatch_frontier_claude_model_uses_claude_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default FRONTIER Claude model uses the Claude agent for tools."""
    calls: dict[str, object] = {}

    def fake_agent(prompt: str, **kwargs: object) -> AgentResult:
        calls["ran"] = True
        return AgentResult(final_text="a", cost_usd=None, duration_s=0.0, turns_used=1)

    monkeypatch.setattr(router, "call_claude_agent", fake_agent)

    route(LlmRequest(tier=Tier.FRONTIER, prompt="x", tools_needed=True))
    assert calls.get("ran") is True


# ── Part 1: transparent hosted-small remap ──────────────────────────────
# ``glm-fleet-flip-safety`` (git-only) Part 1 — the 395-error class:
# classify/summarize pin model="summarizer" (a local-only alias),
# which a hosted OSS endpoint rejects.


def test_dispatch_local_small_uses_explicit_hosted_chain_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit hosted rung supplies the served ID for a local alias request."""
    seen: dict[str, object] = {}

    def fake_compat(req: LlmRequest, *, model: str) -> LlmResult:
        seen["model"] = model
        return LlmResult(
            text="hosted", cost_usd=0.001, turns_used=None, model=model, tier=req.tier
        )

    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_COMPAT, _RunFn(fake_compat))
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda tier: [{"model": "provider/served-small", "transport": "openai_compat"}],
    )
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.delenv("PRECIS_LOCAL_SMALL_HOSTED_MODEL", raising=False)

    out = route(LlmRequest(tier=Tier.SMALL, prompt="x", model="summarizer"))

    assert seen["model"] == "provider/served-small"
    assert out.model == "provider/served-small"


def test_dispatch_local_small_remap_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PRECIS_LOCAL_SMALL_HOSTED_MODEL overrides the compiled hosted default."""
    seen: dict[str, object] = {}

    def fake_compat(req: LlmRequest, *, model: str) -> LlmResult:
        seen["model"] = model
        return LlmResult(
            text="x", cost_usd=None, turns_used=None, model=model, tier=req.tier
        )

    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_COMPAT, _RunFn(fake_compat))
    monkeypatch.setattr(
        router, "resolve_chain", lambda *a, **kw: [Rung(Transport.OPENAI_COMPAT)]
    )
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("PRECIS_LOCAL_SMALL_HOSTED_MODEL", "some/other-small")

    route(LlmRequest(tier=Tier.SMALL, prompt="x", model="rake-lemma"))

    assert seen["model"] == "some/other-small"


def test_dispatch_local_small_preserves_alias_with_url_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicitly configured proxy receives the original alias."""
    import precis.utils.llm.local_client as summ

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            seen["model"] = getattr(config, "model", None)
            seen["url"] = getattr(config, "url", None)

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            return _FakeOpenAI(text="local gloss", total_tokens=3)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.delenv("PRECIS_LLM_BASE_URL", raising=False)
    monkeypatch.setenv("PRECIS_SUMMARIZE_LLM_URL", "http://localhost:9000/v1")

    out = route(LlmRequest(tier=Tier.SMALL, prompt="x", model="summarizer"))

    assert seen["model"] == "summarizer"
    assert seen["url"] == "http://localhost:9000/v1"
    assert out.model == "summarizer"


def test_dispatch_local_small_stays_local_with_hosted_endpoint_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hosted endpoint can coexist with the local summarizer alias."""
    import precis.utils.llm.local_client as summ

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            seen["model"] = getattr(config, "model", None)

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            return _FakeOpenAI(text="x", total_tokens=1)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.delenv("PRECIS_SUMMARIZE_LLM_URL", raising=False)

    route(LlmRequest(tier=Tier.SMALL, prompt="x", model="summarizer"))

    assert seen["model"] == "glm-4.7-flash"


def test_default_summarizer_endpoint_cools_down_after_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import precis.utils.llm.local_client as summ
    from precis.utils.llm import local_serving

    monkeypatch.delenv("PRECIS_SUMMARIZE_LLM_URL", raising=False)
    monkeypatch.setattr(local_serving, "_endpoint_marks", {})
    monkeypatch.setattr(local_serving, "acquire", lambda model: None)
    monkeypatch.setattr(local_serving, "served_locally", lambda model: False)
    monkeypatch.setattr(
        router, "resolve_chain", lambda *a, **kw: [Rung(Transport.LOCAL)]
    )
    complete = Mock(side_effect=ConnectionRefusedError("Connection refused"))
    monkeypatch.setattr(
        summ, "LlmClient", lambda config: SimpleNamespace(complete=complete)
    )
    req = LlmRequest(tier=Tier.SMALL, model="summarizer", prompt="classify this")

    assert route(req).paused
    paused = route(req)
    assert paused.paused and paused.local_endpoint_skipped and paused.retry_at
    assert paused.reason_class == "transport"
    complete.assert_called_once()

    chain = [Rung(Transport.LOCAL), Rung(Transport.OPENAI_COMPAT, model="hosted")]
    monkeypatch.setattr(router, "_summarizer_endpoint_live", lambda: True)
    assert router._skip_unserved_local_rung(chain, "summarizer") == chain
    monkeypatch.setattr(router, "_summarizer_endpoint_live", lambda: False)
    assert router._skip_unserved_local_rung(chain, "summarizer") == chain[1:]


def test_dispatch_served_by_slot_is_never_remapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A local `served_by` slot with a direct endpoint is already correctly
    named for its own local server — the hosted remap must not clobber it,
    even though PRECIS_LLM_BASE_URL is set and the model name is one of the
    local-only aliases (acceptance criterion 1)."""
    from precis.utils.llm import local_serving as ls

    monkeypatch.setattr(
        ls,
        "acquire",
        lambda model: ls.LocalSlot(
            host="h",
            resource=f"llm:{model}",
            reserved=True,
            paused=False,
            endpoint="http://127.0.0.1:11445/v1",
            served_model="qwen-heavy-served",
        ),
    )
    monkeypatch.setattr(ls, "release", lambda slot: None)

    seen: dict[str, object] = {}

    def fake_tools(req: LlmRequest, *, model: str) -> LlmResult:
        seen["model"] = model
        seen["local_url"] = req.local_url
        return LlmResult(
            text="served", cost_usd=None, turns_used=1, model=model, tier=req.tier
        )

    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, _RunFn(fake_tools))
    monkeypatch.setenv("PRECIS_MODEL_SONNET", "qwen-test")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")

    route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True))

    assert seen["model"] == "qwen-heavy-served"  # the slot's own name, not remapped
    assert seen["local_url"] == "http://127.0.0.1:11445/v1"


def test_dispatch_saturated_slot_escape_also_remaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The saturated-local-slot ladder escape (retrying rung 0 against the
    hosted endpoint) is a SEPARATE code path from the normal call_req/
    call_model block — it must also apply the remap (not leave the dead
    local alias on the hosted retry), and not apply it twice."""
    from precis.utils.llm import local_serving as ls

    monkeypatch.setattr(
        ls,
        "acquire",
        lambda model: ls.LocalSlot(
            host="h", resource=f"llm:{model}", reserved=False, paused=True
        ),
    )

    seen: dict[str, object] = {}

    def fake_compat(req: LlmRequest, *, model: str) -> LlmResult:
        seen["model"] = model
        return LlmResult(
            text="x", cost_usd=None, turns_used=None, model=model, tier=req.tier
        )

    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_COMPAT, _RunFn(fake_compat))
    monkeypatch.setenv("PRECIS_LLM_FAILOVER", "1")
    monkeypatch.setattr(
        router, "resolve_chain", lambda *a, **kw: [Rung(Transport.OPENAI_COMPAT)]
    )
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")

    out = route(LlmRequest(tier=Tier.SMALL, prompt="x", model="summarizer"))

    assert seen["model"] == "z-ai/glm-4.7-flash"
    assert out.model == "z-ai/glm-4.7-flash"


def test_hosted_small_model_override_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """live_config override wins over the env var, which wins over the
    compiled default — same precedence as resolve_model."""
    monkeypatch.setattr(
        "precis.utils.llm.live_config.model_override",
        lambda tier: "app-settings/pick" if tier is Tier.SMALL else None,
    )
    monkeypatch.setenv("PRECIS_LOCAL_SMALL_HOSTED_MODEL", "env/pick")
    assert router._hosted_small_model() == "app-settings/pick"


# ── FailoverProvider ladder (LLM-independence safety net) ──────────────

from precis.utils.llm.router import FailoverProvider, Rung


class _FakeProv:
    """A provider returning a scripted LlmResult; records calls + model seen."""

    def __init__(self, result: LlmResult) -> None:
        self._result = result
        self.calls = 0
        self.model_seen: str | None = None

    def run(self, req: LlmRequest, *, model: str) -> LlmResult:
        self.calls += 1
        self.model_seen = model
        return self._result


class _RunFn:
    """A provider wrapping a plain ``(req, *, model) -> LlmResult`` callable —
    for tests that need to inspect the request rather than script a fixed
    result (e.g. checking ``req.local_url`` on a retried rung)."""

    def __init__(self, fn: Callable[..., LlmResult]) -> None:
        self._fn = fn

    def run(self, req: LlmRequest, *, model: str) -> LlmResult:
        return self._fn(req, model=model)


def _ok(text: str, model: str = "m") -> LlmResult:
    return LlmResult(
        text=text, cost_usd=None, turns_used=None, model=model, tier=Tier.FRONTIER
    )


def _err(msg: str, model: str = "m") -> LlmResult:
    return LlmResult(
        text="",
        cost_usd=None,
        turns_used=None,
        model=model,
        tier=Tier.FRONTIER,
        error=msg,
    )


def test_failover_first_rung_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    primary = _FakeProv(_ok("primary out"))
    fallback = _FakeProv(_ok("fallback out"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, primary)
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_AGENT, fallback)

    prov = FailoverProvider(
        [Rung(Transport.OPENAI_TOOLS), Rung(Transport.CLAUDE_AGENT)]
    )
    out = prov.run(LlmRequest(tier=Tier.FRONTIER, prompt="x"), model="oss-model")

    assert out.text == "primary out"
    assert primary.calls == 1
    assert fallback.calls == 0  # short-circuits on success


def test_failover_falls_through_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    primary = _FakeProv(_err("backend down"))
    fallback = _FakeProv(_ok("fallback out"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, primary)
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_AGENT, fallback)

    prov = FailoverProvider(
        [Rung(Transport.OPENAI_TOOLS), Rung(Transport.CLAUDE_AGENT, model="claude-x")]
    )
    out = prov.run(LlmRequest(tier=Tier.FRONTIER, prompt="x"), model="oss-model")

    assert out.text == "fallback out"
    assert primary.calls == 1 and fallback.calls == 1
    assert primary.model_seen == "oss-model"  # rung model=None → given model
    assert fallback.model_seen == "claude-x"  # rung pins its own model


def test_failover_all_error_returns_last(monkeypatch: pytest.MonkeyPatch) -> None:
    primary = _FakeProv(_err("down"))
    fallback = _FakeProv(_err("also down"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, primary)
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_AGENT, fallback)

    prov = FailoverProvider(
        [Rung(Transport.OPENAI_TOOLS), Rung(Transport.CLAUDE_AGENT)]
    )
    out = prov.run(LlmRequest(tier=Tier.FRONTIER, prompt="x"), model="m")

    assert out.error == "also down"  # the last attempt, with its error


def _paused(msg: str, model: str = "m") -> LlmResult:
    return LlmResult(
        text="",
        cost_usd=None,
        turns_used=None,
        model=model,
        tier=Tier.FRONTIER,
        error=msg,
        paused=True,
    )


def test_failover_all_unavailable_returns_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every rung raises unavailability (a timeout) — the ladder exhausts and
    returns the last rung's result, which must still carry ``paused=True`` so
    the caller backs off and retries rather than recording a hard failure."""
    primary = _FakeProv(_paused("primary timed out after 120.0s"))
    fallback = _FakeProv(_paused("fallback timed out after 600.0s"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, primary)
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_AGENT, fallback)

    prov = FailoverProvider(
        [Rung(Transport.OPENAI_TOOLS), Rung(Transport.CLAUDE_AGENT)]
    )
    out = prov.run(LlmRequest(tier=Tier.FRONTIER, prompt="x"), model="m")

    assert out.paused is True
    assert out.error == "fallback timed out after 600.0s"


def test_failover_all_semantic_error_stays_unpaused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 4xx semantic error on every rung stays a plain (unpaused) error — it
    will fail identically on retry, so the ladder must not flag it paused."""
    primary = _FakeProv(_err("400 bad request"))
    fallback = _FakeProv(_err("401 unauthorized"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, primary)
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_AGENT, fallback)

    prov = FailoverProvider(
        [Rung(Transport.OPENAI_TOOLS), Rung(Transport.CLAUDE_AGENT)]
    )
    out = prov.run(LlmRequest(tier=Tier.FRONTIER, prompt="x"), model="m")

    assert out.paused is False
    assert out.error == "401 unauthorized"


def test_failover_accept_gate_rejects_low_quality(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary = _FakeProv(_ok("bad"))
    fallback = _FakeProv(_ok("good"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, primary)
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_AGENT, fallback)

    # accept only results whose text == "good" → primary's error-free "bad" is
    # rejected, falls through to the claude fallback.
    prov = FailoverProvider(
        [Rung(Transport.OPENAI_TOOLS), Rung(Transport.CLAUDE_AGENT)],
        accept=lambda r: r.text == "good",
    )
    out = prov.run(LlmRequest(tier=Tier.FRONTIER, prompt="x"), model="m")

    assert out.text == "good"
    assert primary.calls == 1 and fallback.calls == 1


def test_failover_empty_rungs_rejected() -> None:
    with pytest.raises(ValueError, match="at least one rung"):
        FailoverProvider([])


def test_failover_admit_refusal_returns_budget_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``LlmRequest.admit_attempt`` refusing stops the walk BEFORE dispatch:
    no provider runs, and the refusal carries ``reason_class='budget'`` so
    the grounding budget's caller reads it as an exhausted daily ceiling."""
    primary = _FakeProv(_ok("unused"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, primary)

    prov = FailoverProvider([Rung(Transport.OPENAI_TOOLS)])
    out = prov.run(
        LlmRequest(
            tier=Tier.FRONTIER,
            prompt="x",
            admit_attempt=lambda: False,
        ),
        model="oss-model",
    )

    assert out.error == "provider attempt budget exhausted"
    assert out.reason_class == "budget"
    assert primary.calls == 0


def test_failover_admit_is_consulted_per_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reservation is taken before EVERY provider attempt — a failover
    rung included: rung 0 failing must not let rung 1 dispatch unadmitted."""
    primary = _FakeProv(_err("backend down"))
    fallback = _FakeProv(_ok("fallback out"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, primary)
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_AGENT, fallback)

    admits = iter([True, False])
    prov = FailoverProvider(
        [Rung(Transport.OPENAI_TOOLS), Rung(Transport.CLAUDE_AGENT)]
    )
    out = prov.run(
        LlmRequest(
            tier=Tier.FRONTIER,
            prompt="x",
            admit_attempt=lambda: next(admits),
        ),
        model="oss-model",
    )

    assert out.error == "provider attempt budget exhausted"
    assert out.reason_class == "budget"
    assert primary.calls == 1 and fallback.calls == 0


def test_dispatch_provider_wraps_admitted_requests_in_failover() -> None:
    """``admit_attempt`` forces the ladder through :class:`FailoverProvider`
    even for a single rung — the admission is evaluated per attempt inside
    the walk, not once at dispatch."""
    ladder = [Rung(Transport.OPENAI_TOOLS)]
    admitted = LlmRequest(tier=Tier.FRONTIER, prompt="x", admit_attempt=lambda: True)
    assert isinstance(router._dispatch_provider(ladder, admitted), FailoverProvider)
    plain = LlmRequest(tier=Tier.FRONTIER, prompt="x")
    assert not isinstance(router._dispatch_provider(ladder, plain), FailoverProvider)


# ── the default ladder + claude-default resolution ─────────────────────


def test_failover_ladder_oss_tools_has_claude_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PRECIS_MODEL_OPUS", raising=False)
    ladder = router._failover_ladder(
        Tier.FRONTIER, tools_needed=True, model="qwen-test"
    )
    assert [r.transport for r in ladder] == [
        Transport.OPENAI_TOOLS,
        Transport.CLAUDE_AGENT,
    ]
    # the claude fallback pins the compiled-in claude id…
    assert ladder[1].model == "claude-opus-5-5"


def test_failover_ladder_oss_judge_has_claude_p_fallback() -> None:
    ladder = router._failover_ladder(Tier.MEDIUM, tools_needed=False, model="qwen-test")
    assert [r.transport for r in ladder] == [
        Transport.OPENAI_COMPAT,
        Transport.CLAUDE_P,
    ]


def test_failover_ladder_anthropic_has_no_fallback() -> None:
    ladder = router._failover_ladder(Tier.FRONTIER, tools_needed=True)
    # a claude primary has nothing to fall back to.
    assert [r.transport for r in ladder] == [Transport.CLAUDE_AGENT]


def test_claude_default_big_resolves_sonnet_ignoring_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Capability tiers + placement chains Phase C retired the LOCAL_BIG/_LOCAL_ESCALATION_TIER
    indirection that used to reroute a local tier's claude-fallback rung
    through its cloud analogue (LOCAL_BIG → CLOUD_MID) because LOCAL_BIG's
    own _TIER_MODEL default was an OSS alias ("qwen-heavy"), not a claude id.
    BIG's own row is already claude-sonnet-5-5, so _claude_default reads it
    directly — still ignoring a PRECIS_MODEL_SONNET override that might point
    the primary at an OSS id."""
    monkeypatch.setenv("PRECIS_MODEL_SONNET", "deepseek-ai/DeepSeek-V3")
    assert router._claude_default(Tier.BIG) == "claude-sonnet-5-5"


def test_failover_ladder_small_has_no_claude_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per the roster ("small" skips Anthropic entirely), SMALL's
    ladder stays on the OpenAI-compatible transport for a hosted OSS model."""
    ladder = router._failover_ladder(Tier.SMALL, tools_needed=False, model="qwen-test")
    assert [r.transport for r in ladder] == [Transport.OPENAI_COMPAT]


def test_claude_default_ignores_model_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Even with PRECIS_MODEL_OPUS pointed at an OSS id, the claude fallback
    # resolves the compiled-in claude id — so OSS ids never leak onto claude -p.
    monkeypatch.setenv("PRECIS_MODEL_OPUS", "deepseek-ai/DeepSeek-V3")
    assert router._claude_default(Tier.FRONTIER) == "claude-opus-5-5"


def test_dispatch_failover_flag_falls_back_to_claude(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With failover enabled, an OSS tool loop error falls back to the
    Claude agent using the tier's default Claude model."""
    oss = _FakeProv(_err("oss unreachable"))
    calls: dict[str, object] = {}

    def fake_agent(prompt: str, **kwargs: object) -> AgentResult:
        calls["model"] = kwargs.get("model")
        return AgentResult(
            final_text="claude saved it", cost_usd=None, duration_s=0.0, turns_used=1
        )

    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, oss)
    monkeypatch.setattr(router, "call_claude_agent", fake_agent)
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("PRECIS_LLM_FAILOVER", "1")
    monkeypatch.setenv("PRECIS_MODEL_OPUS", "qwen-test")

    out = route(LlmRequest(tier=Tier.FRONTIER, prompt="x", tools_needed=True))

    assert out.text == "claude saved it"
    assert out.error is None
    assert calls["model"] == "claude-opus-5-5"  # claude fallback, not the OSS id


def test_dispatch_failover_all_rungs_timeout_is_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end: SMALL's ladder has no claude fallback
    (see ``test_failover_ladder_small_has_no_claude_rung``), so its one
    OSS rung timing out exhausts the ladder — the result must still come back
    ``paused=True``, not a plain error that can park the caller's todo."""
    import precis.utils.llm.local_client as summ

    class FakeClient:
        def __init__(self, config: object) -> None:
            pass

        def complete(
            self,
            messages: list[dict[str, str]],
            *,
            extra_body: dict[str, object] | None = None,
        ) -> _FakeOpenAI:
            raise TimeoutError("timed out after 120.0s")

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.setenv("PRECIS_SUMMARIZE_MODEL", "qwen-test")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("PRECIS_LLM_FAILOVER", "1")

    out = route(LlmRequest(tier=Tier.SMALL, prompt="x"))

    assert out.paused is True
    assert out.error is not None and "timed out" in out.error


def test_dispatch_failover_all_rungs_4xx_stays_error_not_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same single-rung ladder, but a 4xx (non-429) semantic failure — it will
    fail identically on retry, so it must stay a plain error, not paused."""
    import precis.utils.llm.local_client as summ

    class FakeClient:
        def __init__(self, config: object) -> None:
            pass

        def complete(
            self,
            messages: list[dict[str, str]],
            *,
            extra_body: dict[str, object] | None = None,
        ) -> _FakeOpenAI:
            raise HTTPError("http://x", 401, "Unauthorized", Message(), None)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.setenv("PRECIS_SUMMARIZE_MODEL", "qwen-test")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("PRECIS_LLM_FAILOVER", "1")

    out = route(LlmRequest(tier=Tier.SMALL, prompt="x"))

    assert out.paused is False
    assert out.error is not None and "401" in out.error


# ── resolve_chain: the chain-override layer (capability tiers + placement chains / §Phase B) ─────
#
# the chain is the always-on resolution path. With no
# ``llm.chain.<tier>`` row set, resolve_chain == _default_chain — a single
# primary rung by default, or the built-in _failover_ladder when
# PRECIS_LLM_FAILOVER is on. An operator override is read regardless of the
# flag (the Phase B unlock — see test_dispatch_chain_override_honored_flag_off).

_LADDER_CASES = [
    (Tier.FRONTIER, True, "qwen-test"),
    (Tier.MEDIUM, False, "qwen-test"),
    (Tier.FRONTIER, True, None),
    (Tier.BIG, True, None),
    (Tier.SMALL, False, "qwen-test"),
]


@pytest.mark.parametrize(("tier", "tools_needed", "model"), _LADDER_CASES)
def test_resolve_chain_no_override_flag_off_is_single_primary_rung(
    monkeypatch: pytest.MonkeyPatch,
    tier: Tier,
    tools_needed: bool,
    model: str | None,
) -> None:
    """Phase B default: no override + failover flag off → a single primary rung
    (``select_transport``), byte-for-byte the pre-Phase-B non-failover path —
    NOT the OSS→claude ladder (which is opt-in)."""
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)

    chain = router.resolve_chain(tier, tools_needed=tools_needed, model=model)

    primary = router.select_transport(tier, tools_needed=tools_needed, model=model)
    assert chain == [Rung(primary, label="primary")]


@pytest.mark.parametrize(("tier", "tools_needed", "model"), _LADDER_CASES)
def test_resolve_chain_no_override_flag_on_matches_failover_ladder(
    monkeypatch: pytest.MonkeyPatch,
    tier: Tier,
    tools_needed: bool,
    model: str | None,
) -> None:
    """With PRECIS_LLM_FAILOVER on, no override falls to the built-in
    auto-failover ladder — byte-for-byte the legacy failover-on behaviour."""
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.setenv("PRECIS_LLM_FAILOVER", "1")
    monkeypatch.delenv("PRECIS_MODEL_OPUS", raising=False)
    monkeypatch.delenv("PRECIS_MODEL_SONNET", raising=False)

    default = router._failover_ladder(tier, tools_needed=tools_needed, model=model)
    chain = router.resolve_chain(tier, tools_needed=tools_needed, model=model)

    assert chain == default


def test_resolve_chain_valid_override_maps_rungs_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda tier: (
            [
                {
                    "placement": "cloud",
                    "model": "z-ai/glm-5.2",
                    "transport": "openai_tools",
                },
                {
                    "placement": "cloud",
                    "model": "claude-opus-5-5",
                    "transport": "claude_agent",
                },
            ]
            if tier is Tier.FRONTIER
            else None
        ),
    )

    chain = router.resolve_chain(Tier.FRONTIER, tools_needed=True, model="qwen-test")

    assert chain == [
        Rung(Transport.OPENAI_TOOLS, model="z-ai/glm-5.2", label="cloud"),
        Rung(Transport.CLAUDE_AGENT, model="claude-opus-5-5", label="cloud"),
    ]


def test_resolve_chain_parses_bare_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """``bare`` is how an operator moves one rung's spend onto ANTHROPIC_API_KEY."""
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [
            {"model": "claude-sonnet-5-5", "transport": "claude_p", "bare": True},
            {"model": "claude-sonnet-5-5", "transport": "claude_p"},
        ],
    )

    chain = router.resolve_chain(Tier.BIG, tools_needed=False)

    assert chain == [
        Rung(Transport.CLAUDE_P, model="claude-sonnet-5-5", label="chain", bare=True),
        # Absent → False. Never inherited from a sibling rung.
        Rung(Transport.CLAUDE_P, model="claude-sonnet-5-5", label="chain", bare=False),
    ]


def test_resolve_chain_non_boolean_bare_degrades_whole_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A billing switch must not be decided by a truthy string typo."""
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [
            {"model": "claude-sonnet-5-5", "transport": "claude_p", "bare": "true"}
        ],
    )

    chain = router.resolve_chain(Tier.BIG, tools_needed=False)

    assert chain == router._default_chain(Tier.BIG, tools_needed=False)
    assert all(not r.bare for r in chain)


def test_provider_for_bare_builds_a_per_rung_claude_provider() -> None:
    """bare can't come off the shared singleton — it would leak onto every
    other caller of that transport."""
    shared = router.provider_for(Transport.CLAUDE_P)
    billed = router.provider_for(Transport.CLAUDE_P, bare=True)

    assert billed is not shared
    # _bare is an implementation detail of the claude providers, not part of the
    # LlmProvider protocol — read it structurally so mypy checks the protocol.
    assert getattr(billed, "_bare", None) is True
    assert getattr(shared, "_bare", None) is False
    # A transport with no notion of claude auth keeps the singleton.
    assert router.provider_for(
        Transport.OPENAI_COMPAT, bare=True
    ) is router.provider_for(Transport.OPENAI_COMPAT)


def test_failover_passes_the_rung_bare_flag_to_the_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: the flag on the rung reaches call_claude_p."""

    seen: list[bool] = []

    def _fake_provider_for(transport: Transport, *, bare: bool = False) -> Any:
        seen.append(bare)

        class _P:
            def run(self, req: Any, *, model: str) -> LlmResult:
                return LlmResult(
                    text="ok",
                    model=model,
                    tier=req.tier,
                    cost_usd=None,
                    turns_used=None,
                )

        return _P()

    monkeypatch.setattr(router, "provider_for", _fake_provider_for, raising=True)

    router.FailoverProvider(
        [Rung(Transport.CLAUDE_P, model="claude-sonnet-5-5", bare=True)]
    ).run(router.LlmRequest(tier=Tier.BIG, prompt="hi"), model="claude-sonnet-5-5")

    assert seen == [True]


def test_resolve_chain_override_placement_missing_labels_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [{"model": "z-ai/glm-5.2", "transport": "openai_tools"}],
    )
    chain = router.resolve_chain(Tier.FRONTIER, tools_needed=True, model="qwen-test")
    assert chain == [Rung(Transport.OPENAI_TOOLS, model="z-ai/glm-5.2", label="chain")]


@pytest.mark.parametrize(
    "bad_rungs",
    [
        # unknown transport
        [{"placement": "cloud", "model": "m", "transport": "carrier_pigeon"}],
        # missing model
        [{"placement": "cloud", "transport": "openai_tools"}],
        # non-string model
        [{"placement": "cloud", "model": 123, "transport": "openai_tools"}],
        # non-object rung
        ["not-a-dict"],
    ],
)
def test_resolve_chain_malformed_override_falls_back_to_ladder(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    bad_rungs: list[object],
) -> None:
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: bad_rungs
    )
    monkeypatch.delenv("PRECIS_MODEL_OPUS", raising=False)

    with caplog.at_level("WARNING"):
        chain = router.resolve_chain(
            Tier.FRONTIER, tools_needed=True, model="qwen-test"
        )

    default = router._default_chain(Tier.FRONTIER, tools_needed=True, model="qwen-test")
    assert chain == default
    assert any("llm-chain" in rec.message for rec in caplog.records)


def test_resolve_chain_empty_override_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty list (as opposed to ``None``) is treated the same as no
    override — not a valid zero-rung chain (FailoverProvider requires ≥1)."""
    monkeypatch.setattr("precis.utils.llm.live_config.chain_override", lambda _tier: [])
    monkeypatch.delenv("PRECIS_MODEL_OPUS", raising=False)

    chain = router.resolve_chain(Tier.FRONTIER, tools_needed=True, model="qwen-test")
    default = router._default_chain(Tier.FRONTIER, tools_needed=True, model="qwen-test")
    assert chain == default


# ── resolve_chain: an openai_compat rung needs PRECIS_LLM_BASE_URL (gr259631) ──
#
# An explicit OpenAI-compatible rung still needs a configured endpoint.
# Without one, resolve_chain must degrade
# it the same way route()'s guard degrades the auto path — fall back to the
# default chain — rather than handing FailoverProvider a rung doomed to fail.


def test_resolve_chain_override_openai_compat_without_base_url_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [
            {
                "placement": "cloud",
                "model": "z-ai/glm-5.2",
                "transport": "openai_compat",
            }
        ],
    )
    monkeypatch.delenv("PRECIS_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("PRECIS_MODEL_OPUS", raising=False)

    with caplog.at_level("WARNING"):
        chain = router.resolve_chain(Tier.FRONTIER, tools_needed=False)

    default = router._default_chain(Tier.FRONTIER, tools_needed=False)
    assert chain == default
    assert Transport.OPENAI_COMPAT not in [r.transport for r in chain]
    assert any("llm-chain" in rec.message for rec in caplog.records)


def test_resolve_chain_override_openai_compat_with_base_url_is_honored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard only fires on a missing base url — a properly configured
    override keeps pinning openai_compat exactly as the operator wrote it."""
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [
            {
                "placement": "cloud",
                "model": "z-ai/glm-5.2",
                "transport": "openai_compat",
            }
        ],
    )
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")

    chain = router.resolve_chain(Tier.FRONTIER, tools_needed=False)

    assert chain == [Rung(Transport.OPENAI_COMPAT, model="z-ai/glm-5.2", label="cloud")]


def test_dispatch_chain_override_openai_compat_without_base_url_falls_back_to_claude(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: the same misconfiguration reaching a real ``route()`` call
    degrades to the claude fallback rung instead of raising per-call."""
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [
            {
                "placement": "cloud",
                "model": "z-ai/glm-5.2",
                "transport": "openai_compat",
            }
        ],
    )
    monkeypatch.delenv("PRECIS_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("PRECIS_MODEL_HAIKU", raising=False)

    def fake_p(prompt: str, **kwargs: object) -> ClaudePResult:
        return ClaudePResult(data={"ok": True}, raw_stdout='{"ok": true}', cost_usd=0.0)

    monkeypatch.setattr(router, "call_claude_p", fake_p)

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="x"))

    assert out.error is None
    assert out.text == '{"ok": true}'


# ── resolve_chain: a tool-using call never lands on a completion wire ────
#
# The regression this pins ran in prod for days. `llm.chain.medium` was set
# to a single `openai_compat` rung, which is a *completion* wire: it accepts
# a tools_needed=True request without complaint and returns prose. Every
# MEDIUM-tier planner tick therefore ran with zero precis verbs, wrote the
# calls it would have made as text, and exited clean — so the job was marked
# succeeded, nothing it was supposed to record got recorded, and route
# re-minted it on the next sweep to do it again. Roughly a third of all
# planner ticks, at a full model run each.


def test_resolve_chain_tool_less_rung_dropped_for_tool_using_call(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The prod shape: the only rung is a completion wire."""
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [
            {
                "placement": "cloud",
                "model": "z-ai/glm-4.7",
                "transport": "openai_compat",
            }
        ],
    )
    monkeypatch.delenv("PRECIS_MODEL_HAIKU", raising=False)
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")

    with caplog.at_level("WARNING"):
        chain = router.resolve_chain(Tier.MEDIUM, tools_needed=True)

    assert chain == router._default_chain(Tier.MEDIUM, tools_needed=True)
    assert all(r.transport.carries_tools for r in chain)
    assert any("tool-less rung" in rec.message for rec in caplog.records)


def test_resolve_chain_tool_less_rung_kept_for_completion_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same chain is *correct* for a tool-less call, so the filter must be
    per-call — not a write-time rejection of the operator's row."""
    override = [
        {"placement": "cloud", "model": "z-ai/glm-4.7", "transport": "openai_compat"}
    ]
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: override
    )
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")

    chain = router.resolve_chain(Tier.MEDIUM, tools_needed=False)

    assert chain == [Rung(Transport.OPENAI_COMPAT, model="z-ai/glm-4.7", label="cloud")]


def test_resolve_chain_mixed_override_keeps_only_tool_carrying_rungs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A partly-usable chain is filtered, not discarded — the operator's
    surviving rungs keep their order and their pinned models."""
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [
            {"placement": "local", "model": "qwen3", "transport": "local"},
            {
                "placement": "cloud",
                "model": "z-ai/glm-5.2",
                "transport": "openai_tools",
            },
            {"placement": "cloud", "model": "sonnet", "transport": "claude_p"},
            {
                "placement": "cloud",
                "model": "claude-opus-5-5",
                "transport": "claude_agent",
            },
        ],
    )

    chain = router.resolve_chain(Tier.FRONTIER, tools_needed=True, model="qwen-test")

    assert chain == [
        Rung(Transport.OPENAI_TOOLS, model="z-ai/glm-5.2", label="cloud"),
        Rung(Transport.CLAUDE_AGENT, model="claude-opus-5-5", label="cloud"),
    ]


@pytest.mark.parametrize("transport", list(Transport))
def test_carries_tools_matches_the_two_agentic_wires(transport: Transport) -> None:
    assert transport.carries_tools is (
        transport in (Transport.CLAUDE_AGENT, Transport.OPENAI_TOOLS)
    )


@pytest.mark.parametrize("tier", list(Tier))
@pytest.mark.parametrize("model", ["claude-sonnet-test", "qwen-test"])
def test_select_transport_and_carries_tools_agree(
    tier: Tier, model: str | None
) -> None:
    """``carries_tools`` is the invariant ``select_transport`` was written
    around; pinning them together stops the two drifting apart.

    ``SMALL`` is the documented exception — tool-less by construction, it
    routes to a completion wire whatever ``tools_needed`` says, so a
    tool-using call on that tier is a caller error rather than a routing one.
    """
    chosen = router.select_transport(tier, tools_needed=True, model=model)
    assert chosen.carries_tools is (tier is not Tier.SMALL)


def test_dispatch_chain_override_honored_flag_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Phase B unlock: an operator ``llm.chain.<tier>`` override is walked
    even with PRECIS_LLM_FAILOVER OFF — Phase A left a set chain inert unless
    the flag was on, so the operator chain editor's rows would have been
    written but never read. Here rung 0 (OSS) errors and route falls through
    to rung 1 (claude), proving the chain drove the routing."""
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    # The hosted-OSS rung needs its endpoint configured or the host-availability
    # gate (gr500371) prunes it up front instead of letting it error in-flight.
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda tier: (
            [
                {
                    "placement": "cloud",
                    "model": "z-ai/glm-5.2",
                    "transport": "openai_tools",
                },
                {
                    "placement": "cloud",
                    "model": "claude-opus-5-5",
                    "transport": "claude_agent",
                },
            ]
            if tier is Tier.FRONTIER
            else None
        ),
    )
    oss = _FakeProv(_err("glm down"))
    claude = _FakeProv(_ok("claude saved it"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, oss)
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_AGENT, claude)

    out = route(LlmRequest(tier=Tier.FRONTIER, prompt="x", tools_needed=True))

    assert out.text == "claude saved it"
    assert out.error is None
    assert oss.calls == 1 and claude.calls == 1
    assert oss.model_seen == "z-ai/glm-5.2"  # rung 0's pinned model
    assert claude.model_seen == "claude-opus-5-5"  # rung 1's pinned model


def test_dispatch_single_rung_chain_override_honors_pinned_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A single-rung operator chain still pins its own model — route must
    wrap it (``ladder[0].model is not None``) so the rung's model reaches the
    provider rather than the tier-resolved default."""
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda tier: (
            [
                {
                    "placement": "cloud",
                    "model": "z-ai/glm-4.7",
                    "transport": "openai_compat",
                }
            ]
            if tier is Tier.MEDIUM
            else None
        ),
    )
    compat = _FakeProv(_ok("ok", model="z-ai/glm-4.7"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_COMPAT, compat)
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="x"))

    assert out.text == "ok"
    assert compat.calls == 1
    assert compat.model_seen == "z-ai/glm-4.7"  # the chain's pin, not haiku


# ── cloud throttle: prune cloud rungs when disabled ───────


def test_rung_is_cloud_classification(monkeypatch: pytest.MonkeyPatch) -> None:
    # operator placement label wins
    assert router._rung_is_cloud(Rung(Transport.OPENAI_TOOLS, model="m", label="cloud"))
    assert not router._rung_is_cloud(
        Rung(Transport.CLAUDE_AGENT, model="m", label="local")
    )
    # transport-intrinsic (no explicit placement)
    assert router._rung_is_cloud(Rung(Transport.CLAUDE_AGENT, label="primary"))
    assert router._rung_is_cloud(Rung(Transport.CLAUDE_P, label="claude-fallback"))
    assert not router._rung_is_cloud(Rung(Transport.LOCAL, label="primary"))
    # OSS transports: hosted (cloud) iff a base url is configured
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    assert router._rung_is_cloud(Rung(Transport.OPENAI_TOOLS, label="oss"))
    monkeypatch.delenv("PRECIS_LLM_BASE_URL", raising=False)
    assert not router._rung_is_cloud(Rung(Transport.OPENAI_TOOLS, label="oss"))


def test_apply_cloud_throttle_noop_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("precis.utils.llm.live_config.cloud_enabled", lambda: True)
    chain = [
        Rung(Transport.CLAUDE_AGENT, label="primary"),
        Rung(Transport.LOCAL, model="q", label="local"),
    ]
    assert router._apply_cloud_throttle(chain) == chain


def test_apply_cloud_throttle_prunes_cloud_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("precis.utils.llm.live_config.cloud_enabled", lambda: False)
    chain = [
        Rung(Transport.OPENAI_TOOLS, model="glm", label="cloud"),
        Rung(Transport.OPENAI_TOOLS, model="qwen", label="local"),
    ]
    assert router._apply_cloud_throttle(chain) == [chain[1]]  # only the local rung


def test_apply_cloud_throttle_empties_cloud_only_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("precis.utils.llm.live_config.cloud_enabled", lambda: False)
    # FRONTIER's default chain is a single claude rung — no local rung to keep.
    chain = [Rung(Transport.CLAUDE_AGENT, label="primary")]
    assert router._apply_cloud_throttle(chain) == []


# ── _skip_unserved_local_rung: drop a dead loopback LOCAL rung 0 ─────────
#
# On a host that doesn't locally serve a model, a leading LOCAL rung has no
# live endpoint — it dials the retired ``:4000`` litellm proxy and ECONNREFUSEs
# every time. This prunes that guaranteed-dead rung so route advances
# straight to the fallback instead of a failover-storm WARN per call.


def test_skip_unserved_local_rung_drops_unserved_local_rung_0(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "precis.utils.llm.local_serving.served_locally", lambda model: False
    )
    monkeypatch.delenv("PRECIS_SUMMARIZE_LLM_URL", raising=False)
    chain = [
        Rung(Transport.LOCAL, model="unserved", label="primary"),
        Rung(Transport.CLAUDE_P, label="claude-fallback"),
    ]

    out = router._skip_unserved_local_rung(chain, "summarizer")

    assert out == chain[1:]


def test_skip_unserved_local_rung_keeps_default_summarizer_when_probe_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """td834797's route: the built-in llama-swap loopback answers the probe,
    so the summarizer rung stays even with no ``served_by`` slot."""
    monkeypatch.setattr(
        "precis.utils.llm.local_serving.served_locally", lambda model: False
    )
    monkeypatch.setattr(router, "_summarizer_endpoint_live", lambda: True)
    monkeypatch.delenv("PRECIS_SUMMARIZE_LLM_URL", raising=False)
    chain = [
        Rung(Transport.LOCAL, model="summarizer", label="primary"),
        Rung(Transport.CLAUDE_P, label="claude-fallback"),
    ]

    assert router._skip_unserved_local_rung(chain, "summarizer") == chain


def test_skip_unserved_local_rung_drops_summarizer_when_probe_dead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr836962: no llama-swap listener on the built-in port → skip to the
    fallback instead of dialing a refused loopback on the first call and
    after every endpoint-down cooldown."""
    monkeypatch.setattr(
        "precis.utils.llm.local_serving.served_locally", lambda model: False
    )
    monkeypatch.setattr(router, "_summarizer_endpoint_live", lambda: False)
    monkeypatch.delenv("PRECIS_SUMMARIZE_LLM_URL", raising=False)
    chain = [
        Rung(Transport.LOCAL, model="summarizer", label="primary"),
        Rung(Transport.CLAUDE_P, label="claude-fallback"),
    ]

    assert router._skip_unserved_local_rung(chain, "summarizer") == chain[1:]


@pytest.mark.parametrize(("platform", "port"), [("darwin", 11445), ("linux", 11444)])
def test_summarizer_endpoint_live_probes_llama_swap_port(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    port: int,
) -> None:
    seen: dict[str, object] = {}

    class _Conn:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *args: object) -> None:
            return None

    def fake_connect(addr: tuple[str, int], timeout: float) -> _Conn:
        seen["addr"] = addr
        seen["timeout"] = timeout
        return _Conn()

    monkeypatch.setattr(router.sys, "platform", platform)
    monkeypatch.setattr(router.socket, "create_connection", fake_connect)
    monkeypatch.setattr(router, "_summarizer_probe_cache", {})

    assert router._summarizer_endpoint_live() is True
    assert seen["addr"] == ("127.0.0.1", port)


def test_summarizer_endpoint_live_reprobes_after_cached_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Mock(return_value=100.0)
    connect = Mock(side_effect=[ConnectionRefusedError(), MagicMock()])
    monkeypatch.setattr(router, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(router.socket, "create_connection", connect)
    monkeypatch.setattr(router, "_summarizer_probe_cache", {})
    monkeypatch.setattr(
        "precis.utils.llm.local_serving.served_locally", lambda model: False
    )
    monkeypatch.delenv("PRECIS_SUMMARIZE_LLM_URL", raising=False)
    chain = [Rung(Transport.LOCAL), Rung(Transport.CLAUDE_P)]

    assert router._skip_unserved_local_rung(chain, "summarizer") == chain[1:]
    clock.return_value += router._SUMMARIZER_PROBE_TTL_S - 1
    assert router._skip_unserved_local_rung(chain, "summarizer") == chain[1:]
    assert connect.call_count == 1

    clock.return_value += 1
    assert router._skip_unserved_local_rung(chain, "summarizer") == chain
    assert connect.call_count == 2


def test_skip_unserved_local_rung_kept_when_served_locally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The maple case: this host DOES serve the model → the rung stays."""
    monkeypatch.setattr(
        "precis.utils.llm.local_serving.served_locally", lambda model: True
    )
    monkeypatch.delenv("PRECIS_SUMMARIZE_LLM_URL", raising=False)
    chain = [
        Rung(Transport.LOCAL, model="served", label="primary"),
        Rung(Transport.CLAUDE_P, label="claude-fallback"),
    ]

    assert router._skip_unserved_local_rung(chain, "summarizer") == chain


def test_skip_unserved_local_rung_kept_when_operator_url_override_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PRECIS_SUMMARIZE_LLM_URL set → an operator pointed the loopback at a
    real endpoint, so the rung isn't dialing the dead default — keep it."""
    monkeypatch.setattr(
        "precis.utils.llm.local_serving.served_locally", lambda model: False
    )
    monkeypatch.setenv("PRECIS_SUMMARIZE_LLM_URL", "http://10.0.0.5:8080/v1")
    chain = [
        Rung(Transport.LOCAL, model="unserved", label="primary"),
        Rung(Transport.CLAUDE_P, label="claude-fallback"),
    ]

    assert router._skip_unserved_local_rung(chain, "summarizer") == chain


def test_skip_unserved_local_rung_single_rung_chain_left_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rung-0-only chain (len < 2) must surface its own error rather than
    be pruned to an empty chain."""
    monkeypatch.setattr(
        "precis.utils.llm.local_serving.served_locally", lambda model: False
    )
    monkeypatch.delenv("PRECIS_SUMMARIZE_LLM_URL", raising=False)
    chain = [Rung(Transport.LOCAL, model="summarizer", label="primary")]

    assert router._skip_unserved_local_rung(chain, "summarizer") == chain


def test_skip_unserved_local_rung_noop_when_rung_0_not_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rung 0 isn't LOCAL (a cloud/tools rung has its own wire) → unchanged."""
    monkeypatch.setattr(
        "precis.utils.llm.local_serving.served_locally", lambda model: False
    )
    monkeypatch.delenv("PRECIS_SUMMARIZE_LLM_URL", raising=False)
    chain = [
        Rung(Transport.OPENAI_TOOLS, model="glm", label="oss"),
        Rung(Transport.CLAUDE_AGENT, label="claude-fallback"),
    ]

    assert router._skip_unserved_local_rung(chain, "glm") == chain


def test_dispatch_cloud_throttle_pauses_cloud_only_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Throttle on + a cloud-only tier (no local rung) → paused (skip-not-fail),
    the provider is never called, and nothing silently degrades to local."""
    monkeypatch.setattr("precis.utils.llm.live_config.cloud_enabled", lambda: False)
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    monkeypatch.delenv("PRECIS_LLM_BASE_URL", raising=False)
    called = _FakeProv(_ok("should not run"))
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_AGENT, called)

    out = route(LlmRequest(tier=Tier.FRONTIER, prompt="x", tools_needed=True))

    assert out.paused is True
    assert out.error is not None and "cloud is disabled" in out.error
    assert called.calls == 0


def test_dispatch_cloud_throttle_drops_to_local_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Throttle on + an operator chain with a local rung → the cloud rung is
    pruned and the local rung runs, keeping the tier flowing."""
    monkeypatch.setattr("precis.utils.llm.live_config.cloud_enabled", lambda: False)
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda tier: (
            [
                {
                    "placement": "cloud",
                    "model": "z-ai/glm-5.2",
                    "transport": "openai_tools",
                },
                {
                    "placement": "local",
                    "model": "qwen-heavy",
                    "transport": "openai_tools",
                },
            ]
            if tier is Tier.BIG
            else None
        ),
    )
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    # The local-labelled openai_tools rung has no PRECIS_LLM_BASE_URL — it
    # rides a served_by slot, so the availability gate needs the host to
    # actually serve the model (gr500371).
    monkeypatch.setattr(
        "precis.utils.llm.local_serving.served_locally", lambda model: True
    )
    prov = _FakeProv(_ok("local qwen out"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, prov)

    out = route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True))

    assert out.text == "local qwen out"
    assert prov.calls == 1
    assert prov.model_seen == "qwen-heavy"  # the local rung; the cloud rung pruned


def test_dispatch_chain_override_falls_through_to_rung_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end: a 2-rung chain override where rung 0's transport errors —
    FailoverProvider walks to rung 1, exactly as the default ladder would."""
    rung0 = _FakeProv(_err("rung0 down"))
    rung1_calls: dict[str, object] = {}

    def fake_agent(prompt: str, **kwargs: object) -> AgentResult:
        rung1_calls["model"] = kwargs.get("model")
        return AgentResult(
            final_text="rung1 saved it", cost_usd=None, duration_s=0.0, turns_used=1
        )

    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, rung0)
    monkeypatch.setattr(router, "call_claude_agent", fake_agent)
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda tier: (
            [
                {
                    "placement": "cloud",
                    "model": "oss-primary",
                    "transport": "openai_tools",
                },
                {
                    "placement": "cloud",
                    "model": "claude-backup",
                    "transport": "claude_agent",
                },
            ]
            if tier is Tier.FRONTIER
            else None
        ),
    )
    monkeypatch.setenv("PRECIS_LLM_FAILOVER", "1")

    out = route(LlmRequest(tier=Tier.FRONTIER, prompt="x", tools_needed=True))

    assert out.text == "rung1 saved it"
    assert out.error is None
    assert rung1_calls["model"] == "claude-backup"


# ── paused local slot degrades into the failover ladder's hosted rung ──


def test_dispatch_paused_local_slot_falls_back_to_hosted_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saturated (paused) local slot serving BIG, with failover on, retries
    rung 0 unmodified — no ``local_url`` override — so it lands on the hosted
    OSS endpoint (OpenRouter) instead of returning the paused error
    immediately. The hosted OSS model uses the OPENAI_TOOLS transport."""
    from precis.utils.llm import local_serving as ls

    monkeypatch.setattr(
        ls,
        "acquire",
        lambda model: ls.LocalSlot(
            host="h", resource=f"llm:{model}", reserved=False, paused=True
        ),
    )

    seen: dict[str, object] = {}

    def fake_tools(req: LlmRequest, *, model: str) -> LlmResult:
        seen["local_url"] = req.local_url
        seen["model"] = model
        return LlmResult(
            text="hosted rung", cost_usd=0.01, turns_used=1, model=model, tier=req.tier
        )

    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, _RunFn(fake_tools))
    monkeypatch.setenv("PRECIS_LLM_FAILOVER", "1")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("PRECIS_MODEL_SONNET", "qwen-test")

    out = route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True))

    assert out.text == "hosted rung"
    assert out.error is None
    assert out.paused is False
    assert seen["local_url"] is None  # rung 0 retried WITHOUT the busy endpoint
    assert seen["model"] == "qwen-test"


def test_dispatch_paused_local_slot_still_falls_to_claude_if_hosted_also_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The paused-slot retry is just rung 0 of the normal ladder — if the
    hosted OSS rung also errors, it falls to the claude rung same as any
    other transport failure."""
    from precis.utils.llm import local_serving as ls

    monkeypatch.setattr(
        ls,
        "acquire",
        lambda model: ls.LocalSlot(
            host="h", resource=f"llm:{model}", reserved=False, paused=True
        ),
    )

    oss = _FakeProv(_err("hosted endpoint also unreachable"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, oss)

    calls: dict[str, object] = {}

    def fake_agent(prompt: str, **kwargs: object) -> AgentResult:
        calls["model"] = kwargs.get("model")
        return AgentResult(
            final_text="claude saved it", cost_usd=None, duration_s=0.0, turns_used=1
        )

    monkeypatch.setattr(router, "call_claude_agent", fake_agent)
    monkeypatch.setenv("PRECIS_LLM_FAILOVER", "1")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("PRECIS_MODEL_SONNET", "qwen-test")

    out = route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True))

    assert out.text == "claude saved it"
    assert out.error is None
    # The claude fallback rung pins BIG's own compiled claude default.
    assert calls["model"] == "claude-sonnet-5-5"


def test_dispatch_paused_local_slot_small_local_transport_stays_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default SMALL model resolves to
    Transport.LOCAL, which has no hosted mode — it always reads the local
    loopback proxy (``LlmConfig.from_env()``), never ``PRECIS_LLM_BASE_URL``.
    A paused slot must NOT retry through it (that would just re-hit the same
    saturated loopback), even with failover on: it should fall straight
    through to the immediate paused result, same as the no-failover case."""
    from precis.utils.llm import local_serving as ls

    monkeypatch.setattr(
        ls,
        "acquire",
        lambda model: ls.LocalSlot(
            host="h", resource=f"llm:{model}", reserved=False, paused=True
        ),
    )

    def _boom(*a: object, **kw: object) -> LlmResult:
        raise AssertionError(
            "LOCAL transport must not be retried on a paused local slot — "
            "it has no hosted escape and would just re-hit the busy loopback"
        )

    monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, _RunFn(_boom))
    monkeypatch.setenv("PRECIS_LLM_FAILOVER", "1")

    out = route(LlmRequest(tier=Tier.SMALL, prompt="x", tools_needed=False))

    assert out.paused is True
    assert "busy" in (out.error or "")


def test_dispatch_paused_local_slot_small_hosted_model_falls_to_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hosted SMALL model resolves to Transport.OPENAI_COMPAT,
    which DOES have a hosted mode — a paused slot should retry rung 0
    unmodified and land on the hosted endpoint, same as BIG."""
    from precis.utils.llm import local_serving as ls

    monkeypatch.setattr(
        ls,
        "acquire",
        lambda model: ls.LocalSlot(
            host="h", resource=f"llm:{model}", reserved=False, paused=True
        ),
    )

    seen: dict[str, object] = {}

    def fake_compat(req: LlmRequest, *, model: str) -> LlmResult:
        seen["local_url"] = req.local_url
        seen["model"] = model
        return LlmResult(
            text="hosted rung", cost_usd=0.01, turns_used=1, model=model, tier=req.tier
        )

    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_COMPAT, _RunFn(fake_compat))
    monkeypatch.setenv("PRECIS_LLM_FAILOVER", "1")
    monkeypatch.setenv("PRECIS_SUMMARIZE_MODEL", "qwen-test")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")

    out = route(LlmRequest(tier=Tier.SMALL, prompt="x", tools_needed=False))

    assert out.text == "hosted rung"
    assert out.error is None
    assert out.paused is False
    assert seen["local_url"] is None  # rung 0 retried WITHOUT the busy endpoint


def test_dispatch_paused_local_slot_without_failover_still_returns_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failover off ⇒ byte-identical to today: a paused slot returns the
    paused result immediately, no ladder to fall back into."""
    from precis.utils.llm import local_serving as ls

    monkeypatch.setattr(
        ls,
        "acquire",
        lambda model: ls.LocalSlot(
            host="h", resource=f"llm:{model}", reserved=False, paused=True
        ),
    )

    def _boom(*a: object, **kw: object) -> LlmResult:
        raise AssertionError("provider must not run on a paused, non-failover slot")

    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, _RunFn(_boom))
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    monkeypatch.setenv("PRECIS_MODEL_SONNET", "qwen-test")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")

    out = route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True))

    assert out.paused is True
    assert "busy" in (out.error or "")


def test_dispatch_draining_local_slot_defers_never_escapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr573250: a drain refusal is not slot saturation — the worker is
    exiting and takes no slot anywhere, so neither paused-slot escape may
    fire: no ladder advance (it would bill a cloud rung the drain is
    avoiding) and no hosted re-point. The call defers on the paused
    busy-gate; the caller retries once the new generation is up."""
    from precis.utils.llm import local_serving as ls

    monkeypatch.setattr(
        ls,
        "acquire",
        lambda model: ls.LocalSlot(
            host="h",
            resource=f"llm:{model}",
            reserved=False,
            paused=True,
            draining=True,
        ),
    )

    def _boom(*a: object, **kw: object) -> LlmResult:
        raise AssertionError(
            "no provider may run on a draining slot — defer, never spill"
        )

    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, _RunFn(_boom))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_COMPAT, _RunFn(_boom))
    monkeypatch.setattr(router, "call_claude_agent", _boom)
    # A 2-rung chain override with a pinned rung-0 model: without the drain
    # gate the ladder-advance escape would run rung 1 here.
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda tier: (
            [
                {
                    "placement": "local",
                    "model": "oss-primary",
                    "transport": "openai_tools",
                },
                {
                    "placement": "cloud",
                    "model": "claude-backup",
                    "transport": "claude_agent",
                },
            ]
            if tier is Tier.BIG
            else None
        ),
    )
    monkeypatch.setenv("PRECIS_LLM_FAILOVER", "1")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")

    out = route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True))

    assert out.paused is True
    assert "drain" in (out.error or "")


# ── FailoverProvider warns when a fallback rung runs (cost visibility) ──


def test_failover_warns_on_fallback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    primary = _FakeProv(_err("oss down"))
    fallback = _FakeProv(_ok("claude saved it"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, primary)
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_AGENT, fallback)

    prov = FailoverProvider(
        [
            Rung(Transport.OPENAI_TOOLS, label="oss"),
            Rung(Transport.CLAUDE_AGENT, label="claude-fallback"),
        ]
    )
    with caplog.at_level(logging.WARNING, logger="precis.utils.llm.router"):
        out = prov.run(LlmRequest(tier=Tier.FRONTIER, prompt="x"), model="m")

    assert out.text == "claude saved it"
    msgs = " ".join(r.getMessage() for r in caplog.records)
    assert "llm-failover" in msgs
    assert "oss" in msgs and "failed: oss down" in msgs  # the failed primary
    assert "fell back to rung 1" in msgs  # the fallback firing


def test_failover_no_warning_when_primary_succeeds(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    primary = _FakeProv(_ok("fine"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, primary)
    monkeypatch.setitem(
        router._PROVIDERS, Transport.CLAUDE_AGENT, _FakeProv(_ok("unused"))
    )
    prov = FailoverProvider(
        [Rung(Transport.OPENAI_TOOLS), Rung(Transport.CLAUDE_AGENT)]
    )
    with caplog.at_level(logging.WARNING, logger="precis.utils.llm.router"):
        prov.run(LlmRequest(tier=Tier.FRONTIER, prompt="x"), model="m")
    assert not [r for r in caplog.records if "llm-failover" in r.getMessage()]


# ── openrouter_routing: variant pin → OpenRouter provider{} block (162624) ──


def test_openrouter_routing_pins_provider_and_quant() -> None:
    from precis.utils.llm.router import openrouter_routing

    body = openrouter_routing(
        {"provider": "DeepInfra", "quant": "fp4", "tag": "deepinfra/fp4"},
        effort="medium",
    )
    assert body["provider"]["order"] == ["deepinfra"]  # slug from the tag
    assert body["provider"]["quantizations"] == ["fp4"]
    assert body["provider"]["allow_fallbacks"] is False
    assert body["provider"]["require_parameters"] is True
    assert body["reasoning"] == {"effort": "medium"}


def test_openrouter_routing_falls_back_to_provider_name() -> None:
    from precis.utils.llm.router import openrouter_routing

    body = openrouter_routing({"provider": "Baidu", "quant": "fp8"})
    assert body["provider"]["order"] == ["baidu"]
    assert body["provider"]["quantizations"] == ["fp8"]
    assert "reasoning" not in body  # no effort → no reasoning block


def test_openrouter_routing_omits_unknown_quant_and_empty() -> None:
    from precis.utils.llm.router import openrouter_routing

    body = openrouter_routing({"provider": "X", "quant": "unknown"})
    assert "quantizations" not in body["provider"]
    assert openrouter_routing(None) == {}  # nothing to pin → bare slug


def test_dispatch_openai_compat_threads_the_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The booked endpoint on the request lands as extra_body on the wire.
    import precis.utils.llm.local_client as summ
    from precis.utils.llm.router import _dispatch_openai_compat

    captured: dict[str, object] = {}

    class _FakeClient:
        def __init__(self, cfg: object) -> None:
            pass

        def complete(self, messages, *, extra_body=None):
            captured["extra_body"] = extra_body
            return summ.LlmResult(text="ok", total_tokens=3)

    monkeypatch.setattr(summ, "LlmClient", _FakeClient)
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "http://backend.example/v1")
    req = LlmRequest(
        tier=Tier.FRONTIER,
        prompt="hi",
        endpoint={"provider": "DeepInfra", "quant": "fp4", "tag": "deepinfra/fp4"},
        effort="high",
    )
    res = _dispatch_openai_compat(req, "z-ai/glm-5.2")
    assert res.error is None and res.text == "ok"
    eb = captured["extra_body"]
    assert eb["provider"]["order"] == ["deepinfra"]  # type: ignore[index]
    assert eb["reasoning"] == {"effort": "high"}  # type: ignore[index]


def _compat_capture_client(
    monkeypatch: pytest.MonkeyPatch, captured: dict[str, object]
) -> None:
    """Wire a fake LlmClient that records the extra_body it was called with."""
    import precis.utils.llm.local_client as summ

    class _FakeClient:
        def __init__(self, cfg: object) -> None:
            pass

        def complete(self, messages, *, extra_body=None):
            captured["extra_body"] = extra_body
            return summ.LlmResult(text="own", total_tokens=3)

    monkeypatch.setattr(summ, "LlmClient", _FakeClient)
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "http://backend.example/v1")


def test_openai_compat_pins_reasoning_off_for_small_judge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A SMALL-tier tool-less call (classify/summarize/triage) pins reasoning
    OFF, so a reasoning model (z-ai/glm-4.7-flash) emits its short JSON answer
    instead of spending the whole 220-token budget on a reasoning trace and
    returning empty content. Regression for the silent 'None' failure that
    burned ~10k classify chunks."""
    from precis.utils.llm.router import _dispatch_openai_compat

    captured: dict[str, object] = {}
    _compat_capture_client(monkeypatch, captured)
    _dispatch_openai_compat(
        LlmRequest(tier=Tier.SMALL, prompt="classify me", tools_needed=False),
        "z-ai/glm-4.7-flash",
    )
    assert captured["extra_body"] == {"reasoning": {"enabled": False}}


def test_openai_compat_honors_explicit_effort_over_reasoning_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the caller explicitly set an effort, honour it — don't force
    reasoning off. The auto-off only guards the default (no-effort) SMALL
    judge shape."""
    from precis.utils.llm.router import _dispatch_openai_compat

    captured: dict[str, object] = {}
    _compat_capture_client(monkeypatch, captured)
    _dispatch_openai_compat(
        LlmRequest(tier=Tier.SMALL, prompt="p", tools_needed=False, effort="low"),
        "z-ai/glm-4.7-flash",
    )
    assert captured["extra_body"]["reasoning"] == {"effort": "low"}  # type: ignore[index]


def test_openai_compat_no_reasoning_off_for_non_small(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Larger / tool-using tiers are not force-disabled — the auto-off is scoped
    to the SMALL tool-less judge shape only (a bigger tier may legitimately
    reason)."""
    from precis.utils.llm.router import _dispatch_openai_compat

    captured: dict[str, object] = {}
    _compat_capture_client(monkeypatch, captured)
    # FRONTIER, no endpoint/effort → nothing to pin → bare call (extra_body {}).
    _dispatch_openai_compat(
        LlmRequest(tier=Tier.FRONTIER, prompt="p", tools_needed=False),
        "z-ai/glm-5.2",
    )
    assert "reasoning" not in (captured["extra_body"] or {})  # type: ignore[operator]


def _local_capture_client(
    monkeypatch: pytest.MonkeyPatch, seen: dict[str, object]
) -> None:
    """Fake LlmClient recording the LlmConfig.timeout it was constructed with."""
    import precis.utils.llm.local_client as summ

    class _FakeClient:
        def __init__(self, config: object) -> None:
            seen["timeout"] = config.timeout  # type: ignore[attr-defined]

        def complete(self, messages, *, extra_body=None):
            return summ.LlmResult(text="ok", total_tokens=1)

    monkeypatch.setattr(summ, "LlmClient", _FakeClient)


def test_dispatch_local_caps_small_tier_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A SMALL-tier local judge caps its timeout to _SMALL_LOCAL_TIMEOUT_S (far
    below the 120s LlmConfig default) so a stuck/flapping loopback proxy fails
    fast → failover, instead of a batch hanging past the worker watchdog
    (2026-07-26 classify stall)."""
    from precis.utils.llm.router import _SMALL_LOCAL_TIMEOUT_S, _dispatch_local

    seen: dict[str, object] = {}
    _local_capture_client(monkeypatch, seen)
    _dispatch_local(LlmRequest(tier=Tier.SMALL, prompt="classify me"), "summarizer")
    assert seen["timeout"] == _SMALL_LOCAL_TIMEOUT_S


def test_dispatch_local_explicit_timeout_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit req.timeout_s overrides the SMALL cap (a caller that
    deliberately wants a different local budget)."""
    from precis.utils.llm.router import _dispatch_local

    seen: dict[str, object] = {}
    _local_capture_client(monkeypatch, seen)
    _dispatch_local(
        LlmRequest(tier=Tier.SMALL, prompt="p", timeout_s=90.0), "summarizer"
    )
    assert seen["timeout"] == 90.0


# ── _provider_api_key: host→vault-key mapping (gripe 159988) ───────────
#
# A provider switch should be a *single* PRECIS_LLM_BASE_URL edit, not also a
# re-copy of the matching key into PRECIS_LLM_API_KEY.


@pytest.mark.parametrize(
    ("base_url", "expected_secret"),
    [
        ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
        ("https://api.deepinfra.com/v1/openai", "DEEPINFRA_API_KEY"),
        # a real subdomain of a known host still routes to that host's key.
        ("https://eu.openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
        # NOT a subdomain of openrouter.ai (a spoof-y lookalike domain) — the
        # host check is anchored, so this must fall through to the generic key.
        ("https://openrouter.ai.evil.example.com/v1", None),
    ],
)
def test_provider_api_key_routes_by_host(
    monkeypatch: pytest.MonkeyPatch, base_url: str, expected_secret: str | None
) -> None:
    import precis.secrets as secrets
    from precis.utils.llm.router import _provider_api_key

    seen: list[str] = []

    def fake_get_secret(name: str, **kw: object) -> str | None:
        seen.append(name)
        return f"key-for-{name}"

    monkeypatch.setattr(secrets, "get_secret", fake_get_secret)

    key = _provider_api_key(base_url)

    if expected_secret is not None:
        assert seen == [expected_secret]
        assert key == f"key-for-{expected_secret}"
    else:
        assert seen == ["PRECIS_LLM_API_KEY"]
        assert key == "key-for-PRECIS_LLM_API_KEY"


def test_provider_api_key_unlisted_host_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import precis.secrets as secrets
    from precis.utils.llm.router import _provider_api_key

    seen: list[str] = []

    def fake_get_secret(name: str, **kw: object) -> str | None:
        seen.append(name)
        return "vault-key" if name == "PRECIS_LLM_API_KEY" else None

    monkeypatch.setattr(secrets, "get_secret", fake_get_secret)

    # a self-hosted vLLM / proxy host isn't in the provider table.
    assert _provider_api_key("http://vllm.internal:8000/v1") == "vault-key"
    assert seen == ["PRECIS_LLM_API_KEY"]


def test_provider_api_key_falls_back_when_provider_secret_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A listed host (OpenRouter) whose specific secret isn't in the vault
    still falls back to PRECIS_LLM_API_KEY — an existing single-key
    deployment keeps working unchanged."""
    import precis.secrets as secrets
    from precis.utils.llm.router import _provider_api_key

    def fake_get_secret(name: str, **kw: object) -> str | None:
        return "generic-key" if name == "PRECIS_LLM_API_KEY" else None

    monkeypatch.setattr(secrets, "get_secret", fake_get_secret)

    assert _provider_api_key("https://openrouter.ai/api/v1") == "generic-key"


def test_provider_api_key_no_host_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    import precis.secrets as secrets
    from precis.utils.llm.router import _provider_api_key

    monkeypatch.setattr(secrets, "get_secret", lambda name, **kw: "fallback-key")

    assert _provider_api_key("") == "fallback-key"


def test_dispatch_openai_compat_uses_openrouter_key_for_openrouter_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: pointing PRECIS_LLM_BASE_URL at OpenRouter alone (no other
    env change) resolves OPENROUTER_API_KEY, not PRECIS_LLM_API_KEY."""
    import precis.secrets as secrets
    import precis.utils.llm.local_client as summ
    from precis.utils.llm.router import _dispatch_openai_compat

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, config: object) -> None:
            seen["api_key"] = getattr(config, "api_key", None)

        def complete(self, messages: list[dict[str, str]]) -> object:
            return summ.LlmResult(text="oss out", total_tokens=3)

    def fake_get_secret(name: str, **kw: object) -> str | None:
        return {
            "OPENROUTER_API_KEY": "or-key",
            "DEEPINFRA_API_KEY": "di-key",
            "PRECIS_LLM_API_KEY": "generic-key",
        }.get(name)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.setattr(secrets, "get_secret", fake_get_secret)
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")

    req = LlmRequest(tier=Tier.FRONTIER, prompt="hi")
    res = _dispatch_openai_compat(req, "z-ai/glm-5.2")

    assert res.error is None
    assert seen["api_key"] == "or-key"

    # Flip the base url to DeepInfra with NOTHING else changed — the key
    # follows automatically.
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://api.deepinfra.com/v1/openai")
    res2 = _dispatch_openai_compat(req, "z-ai/glm-5.2")
    assert res2.error is None
    assert seen["api_key"] == "di-key"


# ── dispatch_async: streaming twin (router-migration Phase 2) ──────────
#
# No ``pytest-asyncio`` in this repo yet; ``asyncio.run()`` inside a plain
# sync test is the lightest way to drive the coroutine without adding a new
# test-time dependency.


def test_dispatch_async_routes_to_streaming_agent_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``tools_needed=True`` (⇒ CLAUDE_AGENT) + ``on_event`` set ⇒
    ``dispatch_async`` awaits the async agent path instead of the sync
    ``ClaudeAgentProvider``."""
    import asyncio

    from precis.utils.llm.router import dispatch_async

    calls: dict[str, object] = {}

    async def fake_agent_async(prompt: str, **kwargs: object) -> AgentResult:
        calls["prompt"] = prompt
        calls["on_event"] = kwargs.get("on_event")
        return AgentResult(
            final_text="streamed", cost_usd=0.1, duration_s=1.0, turns_used=2
        )

    monkeypatch.setattr(router, "call_claude_agent_async", fake_agent_async)
    monkeypatch.delenv("PRECIS_MODEL_SONNET", raising=False)

    async def on_event(evt: dict) -> None:
        pass

    out = asyncio.run(
        dispatch_async(
            LlmRequest(
                tier=Tier.BIG,
                prompt="hi",
                tools_needed=True,
                on_event=on_event,
            )
        )
    )
    assert out.text == "streamed"
    assert out.error is None
    assert calls["prompt"] == "hi"
    assert calls["on_event"] is on_event


def test_dispatch_async_threads_allow_agent_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr836304: ``LlmRequest.allow_agent_container`` reaches the streaming
    transport as ``allow_container``, exactly like the sync
    ``ClaudeAgentProvider`` — the container policy must not be silently
    dropped on the async path before Discord adopts it."""
    import asyncio

    from precis.utils.llm.router import dispatch_async

    seen: list[object] = []

    async def fake_agent_async(prompt: str, **kwargs: object) -> AgentResult:
        seen.append(kwargs.get("allow_container"))
        return AgentResult(
            final_text="streamed", cost_usd=0.1, duration_s=1.0, turns_used=1
        )

    monkeypatch.setattr(router, "call_claude_agent_async", fake_agent_async)

    async def on_event(evt: dict) -> None:
        pass

    asyncio.run(
        dispatch_async(
            LlmRequest(
                tier=Tier.BIG,
                prompt="hi",
                tools_needed=True,
                on_event=on_event,
                allow_agent_container=False,
            )
        )
    )
    assert seen == [False]

    # The default request threads the default policy, unchanged.
    asyncio.run(
        dispatch_async(
            LlmRequest(tier=Tier.BIG, prompt="hi", tools_needed=True, on_event=on_event)
        )
    )
    assert seen == [False, True]


def test_dispatch_async_falls_back_to_sync_dispatch_without_on_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No ``on_event`` ⇒ ``dispatch_async`` delegates straight to the sync
    ``route()``, even for a tools-needed cloud tier."""
    import asyncio

    from precis.utils.llm.router import dispatch_async

    seen: dict[str, object] = {}

    def fake_dispatch(req: LlmRequest) -> LlmResult:
        seen["req"] = req
        return LlmResult(
            text="sync path", cost_usd=None, turns_used=None, model="m", tier=req.tier
        )

    monkeypatch.setattr(router, "route", fake_dispatch)

    out = asyncio.run(
        dispatch_async(LlmRequest(tier=Tier.BIG, prompt="hi", tools_needed=True))
    )
    assert out.text == "sync path"
    assert seen["req"].prompt == "hi"  # type: ignore[attr-defined]


def test_dispatch_async_falls_back_to_sync_dispatch_for_non_agent_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``on_event`` is set, but the resolved transport isn't CLAUDE_AGENT (a
    tool-less tier ⇒ ``claude_p``) ⇒ still delegates to the sync
    ``route()`` — streaming only exists on the agent transport."""
    import asyncio

    from precis.utils.llm.router import dispatch_async

    seen: dict[str, object] = {}

    def fake_dispatch(req: LlmRequest) -> LlmResult:
        seen["called"] = True
        return LlmResult(
            text="sync judge", cost_usd=None, turns_used=None, model="m", tier=req.tier
        )

    monkeypatch.setattr(router, "route", fake_dispatch)

    async def on_event(evt: dict) -> None:
        pass

    out = asyncio.run(
        dispatch_async(
            LlmRequest(
                tier=Tier.MEDIUM,
                prompt="judge",
                tools_needed=False,
                on_event=on_event,
            )
        )
    )
    assert out.text == "sync judge"
    assert seen.get("called") is True


def test_dispatch_async_records_route_log(monkeypatch: pytest.MonkeyPatch) -> None:
    """The streaming branch logs via the same ``_record_dispatch`` call the
    sync path uses."""
    import asyncio

    from precis.utils.llm.router import dispatch_async

    async def fake_agent_async(prompt: str, **kwargs: object) -> AgentResult:
        return AgentResult(
            final_text="streamed", cost_usd=0.1, duration_s=1.0, turns_used=1
        )

    monkeypatch.setattr(router, "call_claude_agent_async", fake_agent_async)

    recorded: dict[str, object] = {}

    def fake_record(
        req: object,
        result: object,
        *,
        transport: object,
        duration_ms: object,
        routed: object = None,
        decision: object = None,
    ) -> None:
        recorded["transport"] = transport
        recorded["routed"] = routed

    monkeypatch.setattr(router, "_record_dispatch", fake_record)

    async def on_event(evt: dict) -> None:
        pass

    asyncio.run(
        dispatch_async(
            LlmRequest(tier=Tier.BIG, prompt="hi", tools_needed=True, on_event=on_event)
        )
    )
    assert recorded["transport"] is Transport.CLAUDE_AGENT
    assert recorded["routed"] == "cloud"


@pytest.mark.parametrize(
    ("stop_reason", "terminal_reason", "exhausted"),
    [
        ("max_turns", None, True),  # OSS tools= loop hit the ceiling
        (None, "max_turns", True),  # claude_agent run hit the ceiling
        ("stop", None, False),  # clean OSS answer
        (None, None, False),  # clean one-shot / agent run
    ],
)
def test_record_dispatch_features_exhausted(
    monkeypatch: pytest.MonkeyPatch,
    stop_reason: str | None,
    terminal_reason: str | None,
    exhausted: bool,
) -> None:
    """`features.exhausted` marks a turn-ceiling exit from EITHER agent loop
    (OSS `stop_reason` / claude_agent `terminal_reason`) — the route-log watch
    for the draft-bound pre-render change reads it."""
    from precis import route_log

    captured: dict[str, object] = {}

    monkeypatch.setattr(route_log, "enabled", lambda: True)
    monkeypatch.setattr(
        route_log, "record_call", lambda rec: captured.update(features=rec.features)
    )

    result = LlmResult(
        text="",
        cost_usd=None,
        turns_used=60,
        model="m",
        tier=Tier.BIG,
        stop_reason=stop_reason,
        terminal_reason=terminal_reason,
    )
    router._record_dispatch(
        LlmRequest(tier=Tier.BIG, prompt="tick", tools_needed=True),
        result,
        transport=Transport.CLAUDE_AGENT,
        duration_ms=1,
    )

    features = captured["features"]
    assert isinstance(features, dict)
    assert features["exhausted"] is exhausted
    assert features["prompt_chars"] == 4  # request-side features still merged


# ── capability tiers + placement chains Phase C: the 4 capability tiers are the only tiers ────────


def test_new_aliases_resolve_to_new_tiers() -> None:
    assert router.PLANNER_TIER_BY_ALIAS["frontier"] is Tier.FRONTIER
    assert router.PLANNER_TIER_BY_ALIAS["big"] is Tier.BIG
    assert router.PLANNER_TIER_BY_ALIAS["medium"] is Tier.MEDIUM
    assert router.PLANNER_TIER_BY_ALIAS["small"] is Tier.SMALL


def test_dispatch_client_default_tier_is_small() -> None:
    """``DispatchClient``'s bare default names the SMALL capability tier."""
    from precis.utils.llm.router import DispatchClient

    assert DispatchClient().tier is Tier.SMALL


def test_cloud_aliases_and_local_alias_resolve_to_capability_tiers() -> None:
    """Capability tiers + placement chains Phase C: the three cloud legacy aliases (opus/sonnet/haiku)
    resolve through the capability tiers, and `local` now pins BIG directly —
    the location-coupled LOCAL_BIG tier this alias used to pin is retired; a
    served OSS model still backs BIG when its chain routes there."""
    assert router.PLANNER_TIER_BY_ALIAS["opus"] is Tier.FRONTIER
    assert router.PLANNER_TIER_BY_ALIAS["sonnet"] is Tier.BIG
    assert router.PLANNER_TIER_BY_ALIAS["haiku"] is Tier.MEDIUM
    assert router.PLANNER_TIER_BY_ALIAS["local"] is Tier.BIG


def test_llm_tag_big_passes_todo_guards_vocab() -> None:
    """`llm_tier='big'` (the new alias) is a valid closed-vocab value — the
    guard is single-sourced from PLANNER_MODEL_ALIASES, so this is a
    regression test on that wiring, not a hardcoded vocab copy."""
    from precis.todo.guards import _LLM_TIER_VALUES

    assert "big" in _LLM_TIER_VALUES
    assert "frontier" in _LLM_TIER_VALUES
    assert "medium" in _LLM_TIER_VALUES
    assert "small" in _LLM_TIER_VALUES
    # legacy vocab still present alongside the new names.
    assert {"opus", "sonnet", "haiku", "local"} <= _LLM_TIER_VALUES


# ── planner_model_choices: the picker source (live chain + catalog meta) ──
#
# Every web model-picker dropdown renders these rows, so ``model`` must be
# the rung route actually tries first (:func:`resolve_chain`'s rung 0),
# not the bare :func:`resolve_model` tier default — else an operator
# ``llm.chain.<tier>`` override (e.g. routing BIG to a local model first)
# would silently lie to the picker.

_ROW_SHAPE = {"alias", "tier", "model", "placement", "fallbacks", "size", "context"}


def test_planner_model_choices_no_overrides_matches_resolve_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no chain override and no store bound, every alias's row carries
    the full picker shape and reports the plain :func:`resolve_model`
    default (a single-rung default chain)."""
    router._card_cache.clear()
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.setattr("precis.budget.meter.active_store", lambda: None)

    rows = router.planner_model_choices()

    assert {r["alias"] for r in rows} == set(router.PLANNER_MODEL_ALIASES)
    for row in rows:
        assert set(row) == _ROW_SHAPE
        tier = router.PLANNER_TIER_BY_ALIAS[row["alias"]]
        assert row["tier"] == tier.value
        assert row["model"] == resolve_model(tier)
        assert row["size"] is None
        assert row["context"] is None


def test_planner_model_choices_chain_override_reports_local_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``llm.chain.big`` override pinning a local rung first shows up on
    every BIG-tier alias (sonnet/big/local) as the live model + placement,
    with the cloud rung carried in ``fallbacks`` — not the stale
    ``resolve_model`` default a picker showed before this change."""
    router._card_cache.clear()
    monkeypatch.setattr("precis.budget.meter.active_store", lambda: None)

    def _chain_override(tier: Tier) -> list[dict] | None:
        if tier is Tier.BIG:
            return [
                {
                    "placement": "local",
                    "model": "qwen-heavy",
                    "transport": "openai_tools",
                },
                {
                    "placement": "cloud",
                    "model": "z-ai/glm-5.2",
                    "transport": "openai_tools",
                },
            ]
        return None

    monkeypatch.setattr("precis.utils.llm.live_config.chain_override", _chain_override)

    rows = {r["alias"]: r for r in router.planner_model_choices()}

    for alias in ("sonnet", "big", "local"):
        row = rows[alias]
        assert row["model"] == "qwen-heavy"
        assert row["placement"] == "local"
        assert row["fallbacks"] == ["z-ai/glm-5.2"]

    # a non-BIG alias is untouched by the override.
    assert rows["haiku"]["model"] == resolve_model(Tier.MEDIUM)


def test_planner_model_choices_no_store_bound_leaves_catalog_fields_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No store bound → ``size``/``context`` degrade to ``None`` on every
    row, and nothing raises."""
    router._card_cache.clear()
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.setattr("precis.budget.meter.active_store", lambda: None)

    rows = router.planner_model_choices()

    assert rows
    for row in rows:
        assert row["size"] is None
        assert row["context"] is None


def test_planner_model_choices_catalog_card_populates_size_and_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A matching ``llm`` catalog card decorates the row with its
    ``params.size`` / ``capability.max_input``."""
    router._card_cache.clear()
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )

    card = SimpleNamespace(
        meta={"params": {"size": "235B"}, "capability": {"max_input": 131072}}
    )

    class _FakeStore:
        def find_ref_by_meta(self, *, kind: str, key: str, value: str) -> object:
            assert kind == "llm"
            assert key == "model_id"
            return card

    monkeypatch.setattr("precis.budget.meter.active_store", lambda: _FakeStore())

    rows = {r["alias"]: r for r in router.planner_model_choices()}

    assert rows["sonnet"]["size"] == "235B"
    assert rows["sonnet"]["context"] == 131072


# ── planner_rung0_model: the concrete OSS model id an affinity gate keys on ──
#
# ``dispatch.py``'s ``_served_model_requirement`` stamps ``meta.requires =
# {"llm:<model>": 1}`` on a minted ``plan_tick`` only when this resolves a
# concrete served-OSS model id — never for a claude/cloud rung 0.


def test_planner_rung0_model_returns_model_for_local_transport_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda tier, **kw: [Rung(Transport.LOCAL, model="qwen-x")],
    )

    assert router.planner_rung0_model("local") == "qwen-x"


def test_planner_rung0_model_returns_model_for_openai_tools_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda tier, **kw: [Rung(Transport.OPENAI_TOOLS, model="qwen3-235b-a22b-2507")],
    )

    assert router.planner_rung0_model("sonnet") == "qwen3-235b-a22b-2507"


def test_planner_rung0_model_none_for_claude_rung0(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cloud/claude rung 0 (no local serving) → None — nothing to gate on."""
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda tier, **kw: [Rung(Transport.CLAUDE_AGENT, model="claude-opus-5-5")],
    )

    assert router.planner_rung0_model("opus") is None


def test_planner_rung0_model_none_when_rung0_has_no_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An OSS-transport rung with no pinned model (inherits the tier default,
    not a concrete served-model id) doesn't resolve to a gate-able model."""
    monkeypatch.setattr(
        router, "resolve_chain", lambda tier, **kw: [Rung(Transport.OPENAI_TOOLS)]
    )

    assert router.planner_rung0_model("local") is None


def test_planner_rung0_model_none_for_empty_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(router, "resolve_chain", lambda tier, **kw: [])

    assert router.planner_rung0_model("opus") is None


def test_planner_rung0_model_job_type_registry_overrides_alias_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registered ``llm.op.<job_type>`` tier override wins over the alias's
    own tier — mirrors ``plan_tick``'s ``_select_planner_transport`` reading
    the same registry, so the affinity gate agrees with the harness the tick
    will actually run under."""
    seen: list[Tier] = []

    def _capture(tier: Tier, **kw: object) -> list[Rung]:
        seen.append(tier)
        return [Rung(Transport.OPENAI_TOOLS, model="qwen-registry")]

    monkeypatch.setattr(router, "resolve_chain", _capture)
    monkeypatch.setattr(
        "precis.utils.llm.operations.resolve_op",
        lambda source: (Tier.BIG, None),
    )

    # "opus" alone maps to FRONTIER, but the job_type registry says BIG.
    result = router.planner_rung0_model("opus", "plan_tick")

    assert result == "qwen-registry"
    assert seen == [Tier.BIG]


def test_planner_rung0_model_no_job_type_uses_alias_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Tier] = []

    def _capture(tier: Tier, **kw: object) -> list[Rung]:
        seen.append(tier)
        return [Rung(Transport.OPENAI_TOOLS, model="qwen-x")]

    monkeypatch.setattr(router, "resolve_chain", _capture)

    router.planner_rung0_model("opus")

    assert seen == [Tier.FRONTIER]


# ── structured LLM selection: _apply_placement / rung_knobs /
# reasoning_to_knobs / resolve_selection (the router half of the structured-
# selection design) ─────────────────────────────────────────────────────


def test_apply_placement_local_keeps_only_local_rungs() -> None:
    chain = [
        Rung(Transport.CLAUDE_AGENT, label="primary"),
        Rung(Transport.OPENAI_TOOLS, model="qwen-heavy", label="local"),
    ]
    assert router._apply_placement(chain, "local") == [chain[1]]


def test_apply_placement_cloud_keeps_only_cloud_rungs() -> None:
    chain = [
        Rung(Transport.CLAUDE_AGENT, label="primary"),
        Rung(Transport.OPENAI_TOOLS, model="qwen-heavy", label="local"),
    ]
    assert router._apply_placement(chain, "cloud") == [chain[0]]


def test_apply_placement_none_is_noop() -> None:
    chain = [
        Rung(Transport.CLAUDE_AGENT, label="primary"),
        Rung(Transport.OPENAI_TOOLS, model="qwen-heavy", label="local"),
    ]
    assert router._apply_placement(chain, None) == chain


def test_apply_placement_unknown_value_is_noop() -> None:
    chain = [
        Rung(Transport.CLAUDE_AGENT, label="primary"),
        Rung(Transport.OPENAI_TOOLS, model="qwen-heavy", label="local"),
    ]
    assert router._apply_placement(chain, "somewhere-else") == chain


def test_dispatch_placement_local_on_cloud_only_chain_is_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tier whose (default, single-primary) chain is cloud-only, dispatched
    with ``placement='local'``, gets an *error* result — not paused — and the
    provider is never called."""
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    called = _FakeProv(_ok("should not run"))
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_AGENT, called)

    out = route(
        LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True, placement="local")
    )

    assert out.paused is False
    assert out.error is not None
    assert "local" in out.error
    assert called.calls == 0


def test_dispatch_placement_local_blocks_saturated_slot_hosted_escape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``placement='local'`` pin must NOT take the saturated-slot escape to
    the hosted endpoint: an operator rung labeled ``local`` (kept by the
    placement filter even with PRECIS_LLM_BASE_URL set) whose serving slot is
    busy gets the paused backoff, never a cloud retry."""
    from precis.utils.llm import local_serving as ls

    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [
            {
                "placement": "local",
                "model": "qwen3-235b-a22b-2507",
                "transport": "openai_tools",
            }
        ],
    )
    monkeypatch.setattr(
        ls,
        "acquire",
        lambda model: ls.LocalSlot(
            host="h", resource=f"llm:{model}", reserved=False, paused=True
        ),
    )
    called = _FakeProv(_ok("should not run"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, called)
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")

    out = route(
        LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True, placement="local")
    )

    assert out.paused is True
    assert out.error is not None and "busy" in out.error
    assert called.calls == 0


# ── require_transport: the strict fenced-transport pin (td573740) ──────
#
# A ``params.envelope``-declared plan_tick pins
# ``require_transport=CLAUDE_AGENT`` because the named envelope's facets
# (the ``--tools`` allowlist, the write-kind env fence) exist only on that
# wire. Strict like ``placement``: an emptied nonempty chain is an *error*
# result, never a silent fall-through to an unboxed rung.


def _stub_fenced_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dark-out every post-filter gate so the fenced-transport tests
    observe only the require_transport pin."""
    monkeypatch.setattr(
        router, "_skip_unserved_local_rung", lambda ladder, model, **kw: ladder
    )
    monkeypatch.setattr(
        router, "_drop_unavailable_rungs", lambda ladder, model: (ladder, [])
    )
    monkeypatch.setattr(router, "_apply_cloud_throttle", lambda ladder: ladder)
    monkeypatch.setattr("precis.utils.llm.local_serving.acquire", lambda model: None)
    monkeypatch.setattr("precis.utils.llm.admit.check_dispatch", lambda *a, **kw: None)
    monkeypatch.setattr("precis.budget.breaker.gate_tier", lambda *a, **kw: None)


def test_require_transport_keeps_only_matching_rungs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An OSS-first ladder under ``require_transport=CLAUDE_AGENT`` runs
    the claude rung — the fenced fall-through the pin exists to close:
    the OSS provider never runs, so the tick can't land unboxed."""
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    oss = _FakeProv(_ok("must not run"))
    claude = _FakeProv(_ok("boxed run"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, oss)
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_AGENT, claude)
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [Rung(Transport.OPENAI_TOOLS), Rung(Transport.CLAUDE_AGENT)],
    )
    _stub_fenced_gates(monkeypatch)

    out = route(
        LlmRequest(
            tier=Tier.FRONTIER,
            prompt="x",
            require_transport=Transport.CLAUDE_AGENT,
        )
    )

    assert out.error is None
    assert out.text == "boxed run"
    assert claude.calls == 1
    assert oss.calls == 0


def test_require_transport_emptied_chain_is_error_not_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chain with no claude_agent rung under ``require_transport`` gets
    an *error* result — not paused, and never a degrade onto the OSS
    rung (which would run the fenced tick unboxed)."""
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    oss = _FakeProv(_ok("must not run"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, oss)
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [Rung(Transport.OPENAI_TOOLS)],
    )
    _stub_fenced_gates(monkeypatch)

    out = route(
        LlmRequest(
            tier=Tier.FRONTIER,
            prompt="x",
            require_transport=Transport.CLAUDE_AGENT,
        )
    )

    assert out.error is not None
    assert "require_transport" in out.error
    assert out.paused is False
    assert oss.calls == 0


def test_require_transport_empty_gate_logs_the_fenced_out_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The emptied-chain gate's log row names the rung the call was
    fenced *out* of — ``ladder[0]`` captured before filtering — not the
    required transport the chain lacked."""
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    monkeypatch.setitem(
        router._PROVIDERS, Transport.OPENAI_TOOLS, _FakeProv(_ok("must not run"))
    )
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [Rung(Transport.OPENAI_TOOLS), Rung(Transport.LOCAL)],
    )
    _stub_fenced_gates(monkeypatch)
    recorded = _capture_route_log(monkeypatch)

    out = route(
        LlmRequest(
            tier=Tier.FRONTIER,
            prompt="x",
            require_transport=Transport.CLAUDE_AGENT,
        )
    )

    assert out.error is not None
    assert len(recorded) == 1
    assert recorded[0].transport == "openai_tools"
    assert recorded[0].features.get("gated") is True


# ── placement_routed (migration 0179): routed intent beside landed rung ──


def _capture_route_log(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    from precis import route_log

    monkeypatch.setattr(route_log, "enabled", lambda: True)
    recorded: list[route_log.LlmCallRecord] = []
    monkeypatch.setattr(route_log, "record_call", lambda rec: recorded.append(rec))
    return recorded


def test_saturated_escape_on_local_labelled_rung_lands_cloud_routed_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An operator rung labelled ``placement: "local"`` whose slot is busy
    retries at the hosted endpoint. That call is billed, so it must land as
    ``cloud`` (the dollar caps exclude ``local``), while the routed intent
    stays ``local`` — the fell-back-to-cloud case the share report counts."""
    from precis.utils.llm import local_serving as ls

    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [
            {
                "placement": "local",
                "model": "qwen3-235b-a22b-2507",
                "transport": "openai_tools",
            }
        ],
    )
    monkeypatch.setattr(
        ls,
        "acquire",
        lambda model: ls.LocalSlot(
            host="h", resource=f"llm:{model}", reserved=False, paused=True
        ),
    )
    monkeypatch.setitem(
        router._PROVIDERS, Transport.OPENAI_TOOLS, _FakeProv(_ok("hosted"))
    )
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    recorded = _capture_route_log(monkeypatch)

    out = route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True))

    assert out.error is None
    assert out.placement == "cloud"
    assert [(r.placement, r.placement_routed) for r in recorded] == [("cloud", "local")]


def test_reserved_local_slot_records_routed_and_landed_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.utils.llm import local_serving as ls

    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [
            {
                "placement": "local",
                "model": "qwen3-235b-a22b-2507",
                "transport": "openai_tools",
            }
        ],
    )
    monkeypatch.setattr(
        ls,
        "acquire",
        lambda model: ls.LocalSlot(
            host="h",
            resource=f"llm:{model}",
            reserved=True,
            paused=False,
            endpoint="http://local-node:8080/v1",
        ),
    )
    monkeypatch.setattr(ls, "release", lambda slot: None)
    monkeypatch.setitem(
        router._PROVIDERS, Transport.OPENAI_TOOLS, _FakeProv(_ok("local"))
    )
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    recorded = _capture_route_log(monkeypatch)

    out = route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True))

    assert out.error is None
    assert [(r.placement, r.placement_routed) for r in recorded] == [("local", "local")]


def test_unserved_local_rung_skip_records_routed_local_landed_cloud(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The serving-aware prune drops a LOCAL rung 0 this host doesn't serve
    before dispatch; the call still counts as routed local."""
    from precis.utils.llm import local_serving as ls

    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [
            {"placement": "local", "model": "unserved", "transport": "local"},
            {"placement": "cloud", "model": "claude-haiku", "transport": "claude_p"},
        ],
    )
    monkeypatch.delenv("PRECIS_SUMMARIZE_LLM_URL", raising=False)
    monkeypatch.setattr(ls, "served_locally", lambda model: False)
    monkeypatch.setattr(ls, "acquire", lambda model: None)
    local = _FakeProv(_ok("should not run"))
    monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, local)
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_P, _FakeProv(_ok("cloud")))
    recorded = _capture_route_log(monkeypatch)

    out = route(LlmRequest(tier=Tier.SMALL, prompt="x"))

    assert out.error is None
    assert local.calls == 0
    assert [(r.placement, r.placement_routed) for r in recorded] == [("cloud", "local")]


def test_routed_placement_slot_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    from precis.utils.llm import local_serving as ls

    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    hosted = Rung(Transport.OPENAI_TOOLS)
    busy = ls.LocalSlot(host="h", resource="llm:m", reserved=False, paused=True)
    held = ls.LocalSlot(
        host="h", resource="llm:m", reserved=True, paused=False, endpoint="http://e"
    )
    slot_only = ls.LocalSlot(host="h", resource="llm:m", reserved=True, paused=False)
    assert router._routed_placement(hosted, None) == "cloud"
    assert router._routed_placement(hosted, busy) == "local"
    assert router._routed_placement(hosted, held) == "local"
    # A reserved slot with no endpoint dispatches on the rung's default wire,
    # so it classifies like the rung — the same rule the landed stamp uses.
    assert router._routed_placement(hosted, slot_only) == "cloud"
    assert router._routed_placement(Rung(Transport.LOCAL), None) == "local"


def test_rung_knobs_claude_p_forwards_thinking_agent_none() -> None:
    """claude_agent ignores every gen knob; claude_p forwards ``thinking``
    on/off only — and only a caller-pinned value (``False`` ⇒
    ``MAX_THINKING_TOKENS=0``, gr506762)."""
    assert router.rung_knobs(Rung(Transport.CLAUDE_AGENT)) == {
        "temperature": False,
        "temp_max": None,
        "thinking": False,
        "effort": False,
    }
    assert router.rung_knobs(Rung(Transport.CLAUDE_P)) == {
        "temperature": False,
        "temp_max": None,
        "thinking": True,
        "effort": False,
    }


def test_rung_knobs_local_supports_temperature_only() -> None:
    assert router.rung_knobs(Rung(Transport.LOCAL)) == {
        "temperature": True,
        "temp_max": 2.0,
        "thinking": False,
        "effort": False,
    }


def test_rung_knobs_openai_compat_supports_everything() -> None:
    assert router.rung_knobs(Rung(Transport.OPENAI_COMPAT)) == {
        "temperature": True,
        "temp_max": 2.0,
        "thinking": True,
        "effort": True,
    }


def test_rung_knobs_openai_tools_thinking_only_when_hosted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    assert router.rung_knobs(Rung(Transport.OPENAI_TOOLS)) == {
        "temperature": True,
        "temp_max": 2.0,
        "thinking": True,
        "effort": False,
    }

    monkeypatch.delenv("PRECIS_LLM_BASE_URL", raising=False)
    assert router.rung_knobs(Rung(Transport.OPENAI_TOOLS)) == {
        "temperature": True,
        "temp_max": 2.0,
        "thinking": False,
        "effort": False,
    }


@pytest.mark.parametrize(
    ("reasoning", "expected"),
    [
        (None, (None, None)),
        ("default", (None, None)),
        ("off", (False, None)),
        ("low", (True, "low")),
        ("medium", (True, "medium")),
        ("high", (True, "high")),
        ("bogus", (None, None)),
    ],
)
def test_reasoning_to_knobs(
    reasoning: str | None, expected: tuple[bool | None, str | None]
) -> None:
    assert router.reasoning_to_knobs(reasoning) == expected


def test_resolve_selection_unknown_alias_returns_error() -> None:
    row = router.resolve_selection("not-a-real-alias")

    assert row["error"] == "unknown tier/alias 'not-a-real-alias'"
    assert row["model"] is None


def test_resolve_selection_happy_path_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    router._card_cache.clear()
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    monkeypatch.setattr("precis.budget.meter.active_store", lambda: None)

    row = router.resolve_selection("sonnet")

    for key in (
        "alias",
        "tier",
        "model",
        "transport",
        "placement_effective",
        "fallbacks",
        "knobs",
        "size",
        "context",
        "warnings",
        "error",
        "temp_default",
    ):
        assert key in row
    assert row["error"] is None
    assert row["alias"] == "sonnet"
    assert row["tier"] == Tier.BIG.value
    assert row["transport"] == Transport.CLAUDE_AGENT.value
    assert row["placement_effective"] == "cloud"
    assert row["knobs"] == router.rung_knobs(Rung(Transport.CLAUDE_AGENT))


def test_resolve_selection_strict_local_empty_is_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)

    row = router.resolve_selection("sonnet", placement="local")

    assert row["error"] == f"no local rung for tier {Tier.BIG.value}"
    assert row["model"] is None


def test_resolve_selection_temperature_warning_on_claude_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    router._card_cache.clear()
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    monkeypatch.setattr("precis.budget.meter.active_store", lambda: None)

    row = router.resolve_selection("sonnet", temperature=0.7)

    assert "temperature is ignored on this route" in row["warnings"]


def test_resolve_selection_reasoning_ignored_warning_on_claude_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A claude rung supports neither ``thinking`` nor ``effort`` — any
    non-default reasoning selection warns it's ignored outright."""
    router._card_cache.clear()
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    monkeypatch.setattr("precis.budget.meter.active_store", lambda: None)

    row = router.resolve_selection("sonnet", reasoning="off")

    assert "reasoning setting is ignored on this route" in row["warnings"]


def test_resolve_selection_temp_default_small_is_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``small`` resolves with its default model to the local
    transport, which honors temperature — so ``temp_default`` falls through
    to the tier default (:data:`_TIER_GEN_DEFAULTS`'s ``0.0`` for SMALL)."""
    router._card_cache.clear()
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    monkeypatch.setattr("precis.budget.meter.active_store", lambda: None)

    row = router.resolve_selection("small")

    assert row["transport"] == Transport.LOCAL.value
    assert row["knobs"]["temperature"] is True
    assert row["temp_default"] == 0.0


def test_resolve_selection_temp_default_none_on_claude_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A claude transport ignores temperature outright — ``temp_default`` is
    ``None`` regardless of the tier's own gen-default."""
    router._card_cache.clear()
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    monkeypatch.setattr("precis.budget.meter.active_store", lambda: None)

    row = router.resolve_selection("sonnet")

    assert row["transport"] == Transport.CLAUDE_AGENT.value
    assert row["knobs"]["temperature"] is False
    assert row["temp_default"] is None


def test_resolve_selection_temp_default_card_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A catalog card's ``gen_defaults.temperature`` (an operator hook — no
    card carries it today) wins over the tier default when in ``[0, 2]``."""
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    monkeypatch.setattr(
        router,
        "_catalog_card_meta",
        lambda model: {"gen_defaults": {"temperature": 0.7}},
    )

    row = router.resolve_selection("small")

    assert row["temp_default"] == 0.7


def test_resolve_selection_temp_default_card_override_out_of_range_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An out-of-range card override (outside ``[0, 2]``) is ignored — falls
    back to the tier default rather than propagating a nonsensical value."""
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    monkeypatch.setattr(
        router, "_catalog_card_meta", lambda model: {"gen_defaults": {"temperature": 5}}
    )

    row = router.resolve_selection("small")

    assert row["temp_default"] == 0.0


def test_resolve_selection_reasoning_level_not_supported_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hosted ``OPENAI_TOOLS`` rung supports on/off (``thinking``) but not
    graded ``effort`` — a "low"/"medium"/"high" pick warns it degrades to
    on/off rather than being silently dropped."""
    router._card_cache.clear()
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    monkeypatch.setenv("PRECIS_MODEL_SONNET", "qwen-test")
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setattr("precis.budget.meter.active_store", lambda: None)

    row = router.resolve_selection("sonnet", reasoning="high")

    assert row["transport"] == Transport.OPENAI_TOOLS.value
    assert (
        "reasoning levels are not supported on this route — on/off only"
        in row["warnings"]
    )


def test_dispatch_async_placement_parity_with_sync_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``dispatch_async`` applies the same strict placement filter as sync
    ``route`` before ever deciding whether to stream — a placement that
    empties the (cloud-only) chain errors out without touching the async
    agent path."""
    import asyncio

    from precis.utils.llm.router import dispatch_async

    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)

    async def fake_agent_async(prompt: str, **kwargs: object) -> AgentResult:
        raise AssertionError("should not be called — placement filter must fire first")

    monkeypatch.setattr(router, "call_claude_agent_async", fake_agent_async)

    async def on_event(evt: dict) -> None:
        pass

    out = asyncio.run(
        dispatch_async(
            LlmRequest(
                tier=Tier.BIG,
                prompt="hi",
                tools_needed=True,
                on_event=on_event,
                placement="local",
            )
        )
    )

    assert out.paused is False
    assert out.error is not None
    assert "local" in out.error


# ── llm.op.<source> `chain`: a per-operation chain override ──────────────
#
# The summariser shape: rung 0 is the real local wire (Transport.LOCAL, bare
# served id), rung 1 the hosted cloud model. Separate fakes per transport let
# each test say which rung ran and with what model.

_OP_LOCAL_CHAIN = [
    {"transport": "local", "model": "glm-4.7-flash", "placement": "local"},
    {
        "transport": "openai_compat",
        "model": "z-ai/glm-4.7-flash",
        "placement": "cloud",
    },
]


class _Rec:
    """Provider fake recording ``(model, local_url)`` per call."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.calls: list[tuple[str, str | None]] = []

    def run(self, req: LlmRequest, *, model: str) -> LlmResult:
        self.calls.append((model, req.local_url))
        return _ok(self.text, model=model)


def _op_chain_setup(
    monkeypatch: pytest.MonkeyPatch,
    op_rows: dict[str, dict[str, Any]],
) -> tuple[_Rec, _Rec, _Rec]:
    """Tier chain = one distinctive claude_p rung; ``op_rows`` seeds the
    ``llm.op.<source>`` overrides. Returns (local, cloud, tier) fakes."""
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [
            {"placement": "cloud", "model": "tier-chain-model", "transport": "claude_p"}
        ],
    )
    monkeypatch.setattr(
        "precis.utils.llm.live_config.op_override",
        lambda source: op_rows.get(source),
    )
    local, cloud, tier = _Rec("local"), _Rec("cloud"), _Rec("tier chain")
    monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, local)
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_COMPAT, cloud)
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_P, tier)
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.delenv("PRECIS_SUMMARIZE_LLM_URL", raising=False)
    return local, cloud, tier


def _serving(
    monkeypatch: pytest.MonkeyPatch, *, served: bool, slot: Any = None
) -> None:
    from precis.utils.llm import local_serving as ls

    monkeypatch.setattr(ls, "served_locally", lambda model: served)
    monkeypatch.setattr(ls, "acquire", lambda model: slot)
    monkeypatch.setattr(ls, "release", lambda s: None)


def _summ(**kw: Any) -> LlmRequest:
    return LlmRequest(tier=Tier.SMALL, prompt="x", source="llm_summarize", **kw)


_ROW = {"llm_summarize": {"chain": _OP_LOCAL_CHAIN}}


def test_op_chain_applies_to_its_source_only(monkeypatch: pytest.MonkeyPatch) -> None:
    local, cloud, tier = _op_chain_setup(monkeypatch, _ROW)
    _serving(monkeypatch, served=True)

    mine = route(_summ())
    other = route(LlmRequest(tier=Tier.SMALL, prompt="x", source="classify"))

    assert mine.text == "local"
    assert local.calls == [("glm-4.7-flash", None)]
    assert other.text == "tier chain"
    assert tier.calls == [("tier-chain-model", None)]
    assert cloud.calls == []


def test_op_chain_absent_is_tier_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    local, cloud, tier = _op_chain_setup(monkeypatch, {})
    _serving(monkeypatch, served=True)

    out = route(_summ())

    assert out.text == "tier chain"
    assert local.calls == [] and cloud.calls == []


@pytest.mark.parametrize(
    "bad_chain",
    [
        "not-a-list",
        [],
        [{"transport": "local"}],
        [{"transport": "nope", "model": "m"}],
        [{"transport": "local", "model": "m", "bare": "yes"}],
    ],
)
def test_op_chain_malformed_uses_tier_chain_and_warns_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    bad_chain: object,
) -> None:
    from precis.utils.llm import operations

    operations._warned.clear()
    local, cloud, _tier = _op_chain_setup(
        monkeypatch, {"llm_summarize": {"chain": bad_chain}}
    )
    _serving(monkeypatch, served=True)

    with caplog.at_level("WARNING", logger="precis.utils.llm.operations"):
        outs = [route(_summ()), route(_summ())]

    assert [o.text for o in outs] == ["tier chain", "tier chain"]
    assert local.calls == [] and cloud.calls == []
    warns = [r for r in caplog.records if "using the default" in r.getMessage()]
    assert len(warns) == 1  # once per (source, reason), not per call


def test_op_chain_ignored_for_non_allow_listed_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local, cloud, _tier = _op_chain_setup(
        monkeypatch, {"not_registered": {"chain": _OP_LOCAL_CHAIN}}
    )
    _serving(monkeypatch, served=True)

    out = route(LlmRequest(tier=Tier.SMALL, prompt="x", source="not_registered"))

    assert out.text == "tier chain"
    assert local.calls == [] and cloud.calls == []


def test_op_chain_saturated_slot_advances_to_cloud_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Saturated local slot: rung 1 runs with ITS pinned model, stamped cloud,
    routed local; the bare served id never reaches the hosted endpoint."""
    from precis.utils.llm import local_serving as ls

    local, cloud, _tier = _op_chain_setup(monkeypatch, _ROW)
    _serving(
        monkeypatch,
        served=True,
        slot=ls.LocalSlot(
            host="h", resource="llm:glm-4.7-flash", reserved=False, paused=True
        ),
    )
    recorded = _capture_route_log(monkeypatch)

    out = route(_summ())

    assert out.paused is False and out.error is None
    assert cloud.calls == [("z-ai/glm-4.7-flash", None)]
    assert local.calls == []
    assert out.placement == "cloud"
    assert [(r.placement, r.placement_routed) for r in recorded] == [("cloud", "local")]
    assert recorded[0].transport == "openai_compat"


def test_op_chain_reserved_slot_dispatches_to_slot_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.utils.llm import local_serving as ls

    local, cloud, _tier = _op_chain_setup(monkeypatch, _ROW)
    _serving(
        monkeypatch,
        served=True,
        slot=ls.LocalSlot(
            host="h",
            resource="llm:glm-4.7-flash",
            reserved=True,
            paused=False,
            endpoint="http://local-node:8080/v1",
        ),
    )
    recorded = _capture_route_log(monkeypatch)

    out = route(_summ())

    assert out.error is None
    assert local.calls == [("glm-4.7-flash", "http://local-node:8080/v1")]
    assert cloud.calls == []
    assert [(r.placement, r.placement_routed) for r in recorded] == [("local", "local")]


def test_op_chain_unserved_host_prunes_local_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No endpoint for the model on this host (not served, not behind a LAN
    served_by): the LOCAL rung 0 is pruned, so the call goes straight to the
    cloud rung — nothing is sent to the dead loopback wire."""
    local, cloud, _tier = _op_chain_setup(monkeypatch, _ROW)
    _serving(monkeypatch, served=False)
    recorded = _capture_route_log(monkeypatch)

    out = route(_summ())

    assert out.text == "cloud"
    assert local.calls == []
    assert cloud.calls == [("z-ai/glm-4.7-flash", None)]
    assert [(r.placement, r.placement_routed) for r in recorded] == [("cloud", "local")]


def test_op_chain_keeps_request_pinned_summarizer_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chain = [{**_OP_LOCAL_CHAIN[0], "model": "summarizer"}, _OP_LOCAL_CHAIN[1]]
    local, cloud, _tier = _op_chain_setup(
        monkeypatch, {"llm_summarize": {"chain": chain}}
    )
    _serving(monkeypatch, served=False)
    probe = Mock(return_value=False)
    monkeypatch.setattr(router, "_summarizer_endpoint_live", probe)
    endpoint = "http://localhost:8000/v1"

    out = route(_summ(local_url=endpoint))

    assert out.text == "local"
    assert local.calls == [("summarizer", endpoint)]
    assert cloud.calls == []
    probe.assert_not_called()


def test_op_chain_lan_served_host_keeps_local_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host that reaches the model through a LAN served_by entry (served_locally
    True, slot carries the remote endpoint) keeps the LOCAL rung."""
    from precis.utils.llm import local_serving as ls

    local, cloud, _tier = _op_chain_setup(monkeypatch, _ROW)
    _serving(
        monkeypatch,
        served=True,
        slot=ls.LocalSlot(
            host="otherhost",
            resource="llm:glm-4.7-flash",
            reserved=True,
            paused=False,
            endpoint="http://203.0.113.10:8080/v1",
        ),
    )

    out = route(_summ())

    assert out.text == "local"
    assert local.calls == [("glm-4.7-flash", "http://203.0.113.10:8080/v1")]
    assert cloud.calls == []


def test_op_chain_placement_local_pins_rung_0_and_saturation_pauses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.utils.llm import local_serving as ls

    local, cloud, _tier = _op_chain_setup(monkeypatch, _ROW)
    _serving(monkeypatch, served=True)
    ok = route(_summ(placement="local"))
    assert ok.text == "local" and cloud.calls == []

    _serving(
        monkeypatch,
        served=True,
        slot=ls.LocalSlot(
            host="h", resource="llm:glm-4.7-flash", reserved=False, paused=True
        ),
    )
    busy = route(_summ(placement="local"))

    assert busy.paused is True
    assert busy.error is not None and "busy" in busy.error
    assert cloud.calls == []  # no escape off the local rung


def test_op_chain_placement_without_matching_rung_names_the_op_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _op_chain_setup(
        monkeypatch,
        {"llm_summarize": {"chain": [_OP_LOCAL_CHAIN[1]]}},
    )
    _serving(monkeypatch, served=True)

    out = route(_summ(placement="local"))

    assert out.error is not None
    assert "llm.op.llm_summarize chain" in out.error


def test_op_chain_cloud_throttle_prunes_the_cloud_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.utils.llm import local_serving as ls

    local, cloud, _tier = _op_chain_setup(monkeypatch, _ROW)
    monkeypatch.setattr("precis.utils.llm.live_config.cloud_enabled", lambda: False)
    _serving(monkeypatch, served=True)
    assert route(_summ()).text == "local"

    # Saturated + only the local rung left: paused, never a cloud call.
    _serving(
        monkeypatch,
        served=True,
        slot=ls.LocalSlot(
            host="h", resource="llm:glm-4.7-flash", reserved=False, paused=True
        ),
    )
    busy = route(_summ())
    assert busy.paused is True
    assert cloud.calls == []


@pytest.fixture(autouse=True)
def _reset_op_chain_warned() -> Any:
    from precis.utils.llm import operations

    operations._warned.clear()
    yield
    operations._warned.clear()


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SMALL-lane in-process retry (``router._run_with_retry``) backs off
    for real seconds; nothing here tests the backoff itself
    (``test_llm_failure_classification`` does), so sleep through a no-op."""
    monkeypatch.setattr(router, "_retry_sleep", lambda _s: None)


def _saturated(monkeypatch: pytest.MonkeyPatch) -> tuple[_Rec, _Rec]:
    from precis.utils.llm import local_serving as ls

    local, cloud, _tier = _op_chain_setup(monkeypatch, _ROW)
    _serving(
        monkeypatch,
        served=True,
        slot=ls.LocalSlot(
            host="h", resource="llm:glm-4.7-flash", reserved=False, paused=True
        ),
    )
    return local, cloud


def test_op_chain_escape_breaker_trip_on_next_rung_pauses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rung 0 (local) gates free; the escape re-gates rung 1's resource."""
    local, cloud = _saturated(monkeypatch)
    seen: list[tuple[str, bool]] = []

    def gate(
        tier: Tier, *, transport: str, local: bool, bare: bool, **_kw: Any
    ) -> str | None:
        seen.append((transport, local))
        return None if local else "dollar cap hit"

    monkeypatch.setattr("precis.budget.breaker.gate_tier", gate)

    out = route(_summ())

    assert out.paused is True and out.error == "dollar cap hit"
    assert cloud.calls == [] and local.calls == []
    assert seen == [("local", True), ("openai_compat", False)]


def test_op_chain_escape_admission_refusal_on_next_rung_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local, cloud = _saturated(monkeypatch)
    models: list[str] = []

    def check(req: LlmRequest, *, model: str, transport: Transport) -> str | None:
        models.append(model)
        return "window too small" if transport is Transport.OPENAI_COMPAT else None

    monkeypatch.setattr("precis.utils.llm.admit.check_dispatch", check)

    out = route(_summ())

    assert out.error == "window too small" and out.paused is False
    assert cloud.calls == [] and local.calls == []
    assert models[-1] == "z-ai/glm-4.7-flash"


def test_op_chain_escape_passes_gates_and_runs_next_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local, cloud = _saturated(monkeypatch)
    monkeypatch.setattr("precis.budget.breaker.gate_tier", lambda tier, **kw: None)
    monkeypatch.setattr("precis.utils.llm.admit.check_dispatch", lambda req, **kw: None)

    out = route(_summ())

    assert out.text == "cloud" and out.placement == "cloud"
    assert cloud.calls == [("z-ai/glm-4.7-flash", None)]
    assert local.calls == []


# The old hosted re-point (single-rung / unpinned rung 0) keeps its own
# coverage: test_dispatch_paused_local_slot_falls_back_to_hosted_rung (unpinned
# rung 0 in a 2-rung failover ladder) and
# test_saturated_escape_on_local_labelled_rung_lands_cloud_routed_local
# (single pinned rung).


# ── quota fallback (OpDefault.quota_fallback — the casts) ──────────────
#
# A ``quota``-class breaker trip on a subscription rung (a non-bare
# claude-OAuth transport) walks the same ladder to the next rung that
# doesn't draw subscription quota — but only for an op that opted in, and
# only while the op's UTC-day fallback spend is under
# ``llm.quota_fallback_daily_usd``. Mirrors the op-chain tests: the
# meditation chain's rung 0 is ``claude_agent`` (subscription), rung 1 the
# non-subscription fallback.

_CAST_QUOTA_CHAIN = [
    {
        "transport": "claude_agent",
        "model": "claude-sonnet-5-5",
        "placement": "cloud",
    },
    {
        "transport": "openai_tools",
        "model": "gpt-oss-120b",
        "placement": "local",
    },
]


def _cast_quota_setup(
    monkeypatch: pytest.MonkeyPatch,
    op_rows: dict[str, dict[str, Any]],
    *,
    fallback_spent: float = 0.0,
) -> tuple[_Rec, _Rec]:
    """``llm.op.<source>`` overrides + provider fakes for the cast chain's
    two wires. Returns the ``(agent, oss)`` call recorders.

    ``fallback_spent`` stubs the op's recorded UTC-day fallback spend —
    without a bound store the real accounting fails closed (``inf`` →
    capped), so tests that expect the escape to fire pin ``0.0`` (well
    under the $2 default cap) and cap tests pin an over-cap figure.
    """
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.setattr(
        "precis.utils.llm.live_config.op_override",
        lambda source: op_rows.get(source),
    )
    monkeypatch.setattr(
        router, "_quota_fallback_spent_usd", lambda _source: fallback_spent
    )
    agent, oss = _Rec("subscription"), _Rec("fallback")
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_AGENT, agent)
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, oss)
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.delenv("PRECIS_SUMMARIZE_LLM_URL", raising=False)
    _serving(monkeypatch, served=False)
    return agent, oss


def _cast_req(source: str = "meditation") -> LlmRequest:
    return LlmRequest(tier=Tier.BIG, tools_needed=True, prompt="x", source=source)


def test_quota_paused_cast_falls_back_to_non_subscription_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rung 0 quota-pauses → the chain's next non-subscription rung runs,
    and the route-log row names the rung that landed it."""
    agent, oss = _cast_quota_setup(
        monkeypatch, {"meditation": {"chain": _CAST_QUOTA_CHAIN}}
    )
    gated: list[str] = []

    def gate(
        tier: Tier, *, transport: str, local: bool, bare: bool, **_kw: Any
    ) -> str | None:
        gated.append(transport)
        if transport == "claude_agent":
            return "claude quota window exhausted — paused"
        return None

    monkeypatch.setattr("precis.budget.breaker.gate_tier", gate)
    monkeypatch.setattr("precis.utils.llm.admit.check_dispatch", lambda req, **kw: None)
    recorded = _capture_route_log(monkeypatch)

    out = route(_cast_req())

    assert out.text == "fallback" and out.error is None and out.paused is False
    assert agent.calls == [] and oss.calls == [("gpt-oss-120b", None)]
    # Gated twice: the subscription rung tripped, then the fallback rung was
    # re-gated on the resource IT spends before dispatch.
    assert gated == ["claude_agent", "openai_tools"]
    fb = recorded[0].features["quota_fallback"]
    assert fb["paused_rung"] == "claude_agent"
    assert fb["transport"] == "openai_tools" and fb["model"] == "gpt-oss-120b"


def test_unpaused_cast_uses_the_subscription_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No quota pause → rung 0 (claude_agent) runs; the fallback stays silent."""
    agent, oss = _cast_quota_setup(
        monkeypatch, {"meditation": {"chain": _CAST_QUOTA_CHAIN}}
    )
    monkeypatch.setattr("precis.budget.breaker.gate_tier", lambda *a, **kw: None)
    monkeypatch.setattr("precis.utils.llm.admit.check_dispatch", lambda req, **kw: None)

    out = route(_cast_req())

    assert out.text == "subscription"
    assert agent.calls == [("claude-sonnet-5-5", None)] and oss.calls == []


def test_quota_paused_cast_with_no_fallback_rung_pauses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every rung draws the subscription → today's paused behaviour stands."""
    agent, oss = _cast_quota_setup(
        monkeypatch, {"meditation": {"chain": [_CAST_QUOTA_CHAIN[0]]}}
    )
    monkeypatch.setattr(
        "precis.budget.breaker.gate_tier",
        lambda *a, **kw: "claude quota window exhausted — paused",
    )

    out = route(_cast_req())

    assert out.paused is True and out.error == "claude quota window exhausted — paused"
    assert agent.calls == [] and oss.calls == []


def test_quota_paused_non_opted_op_still_pauses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fallback is a per-op opt-in: ``chase:verify``'s chain has the same
    non-subscription rung but the op never asked — a pause, not a silent
    downgrade onto a rung the pass never priced in."""
    agent, oss = _cast_quota_setup(
        monkeypatch, {"chase:verify": {"chain": _CAST_QUOTA_CHAIN}}
    )
    monkeypatch.setattr(
        "precis.budget.breaker.gate_tier",
        lambda *a, **kw: "claude quota window exhausted — paused",
    )

    out = route(_cast_req(source="chase:verify"))

    assert out.paused is True
    assert agent.calls == [] and oss.calls == []


def test_quota_fallback_re_gates_the_fallback_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fallback rung is gated on ITS resource — a dollar-capped rung
    still pauses (``budget`` class), it doesn't get a free pass."""
    agent, oss = _cast_quota_setup(
        monkeypatch, {"meditation": {"chain": _CAST_QUOTA_CHAIN}}
    )

    def gate(
        tier: Tier, *, transport: str, local: bool, bare: bool, **_kw: Any
    ) -> str | None:
        if transport == "claude_agent":
            return "claude quota window exhausted — paused"
        if transport == "openai_tools":
            return "budget: daily cap $5.00 reached — paused"
        return None

    monkeypatch.setattr("precis.budget.breaker.gate_tier", gate)

    out = route(_cast_req())

    assert out.paused is True
    assert out.error == "budget: daily cap $5.00 reached — paused"
    assert out.reason_class == "budget"
    assert agent.calls == [] and oss.calls == []


def test_quota_fallback_tallies_one_served_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fallback call is ONE logical call: the refused rung-0 gate skips its
    tally so /budget reads exactly one ``served`` row — no ``paused`` row for
    a call that was in fact served (the degraded re-ask, which does show both,
    is two calls)."""
    agent, oss = _cast_quota_setup(
        monkeypatch, {"meditation": {"chain": _CAST_QUOTA_CHAIN}}
    )
    recorded: list[str] = []
    # The manual tally for an armed-but-admitted gate writes through the same
    # outcomes.record the gate's own tally uses.
    monkeypatch.setattr(
        "precis.budget.outcomes.record",
        lambda _st, _cls, outcome: recorded.append(outcome),
    )

    def gate(
        tier: Tier, *, transport: str, tally: bool = False, **_kw: Any
    ) -> str | None:
        reason = (
            "claude quota window exhausted — paused"
            if transport == "claude_agent"
            else None
        )
        if tally:
            # gate_tier's contract: tally=True writes the decision's row.
            recorded.append("paused" if reason else "served")
        return reason

    monkeypatch.setattr("precis.budget.breaker.gate_tier", gate)
    monkeypatch.setattr("precis.utils.llm.admit.check_dispatch", lambda req, **kw: None)

    out = route(_cast_req())

    assert out.text == "fallback"
    assert recorded == ["served"]


def test_quota_fallback_cap_reached_stays_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At/over the op's UTC-day fallback cap the escape is dark — the quota
    pause stands exactly as an unarmed op's: one ``paused`` tally row from
    the rung-0 gate itself, no rung dispatched."""
    agent, oss = _cast_quota_setup(
        monkeypatch,
        {"meditation": {"chain": _CAST_QUOTA_CHAIN}},
        fallback_spent=9.99,  # over the $5 default llm.quota_fallback_daily_usd
    )
    gated: list[tuple[str, bool]] = []
    recorded: list[str] = []
    monkeypatch.setattr(
        "precis.budget.outcomes.record",
        lambda _st, _cls, outcome: recorded.append(outcome),
    )

    def gate(
        tier: Tier, *, transport: str, tally: bool = False, **_kw: Any
    ) -> str | None:
        gated.append((transport, tally))
        reason = (
            "claude quota window exhausted — paused"
            if transport == "claude_agent"
            else None
        )
        if tally:
            recorded.append("paused" if reason else "served")
        return reason

    monkeypatch.setattr("precis.budget.breaker.gate_tier", gate)

    out = route(_cast_req())

    assert out.paused is True and out.reason_class == "quota"
    assert out.error == "claude quota window exhausted — paused"
    assert agent.calls == [] and oss.calls == []
    # Capped ⇒ not armed: the one gate ran tallied — /budget's single
    # ``paused`` row — and no fallback rung was gated at all.
    assert gated == [("claude_agent", True)]
    assert recorded == ["paused"]


# ── taproot:dedup quota fallback (gr639347) ─────────────────────────────
#
# The judge's opt-in is its OpDefault (``quota_fallback=True`` — the
# 2026-11-11 window that paused every mint for ~17 h), so an
# ``llm.op.taproot:dedup`` ``chain`` carrying a non-subscription rung is
# all the escape needs. Here: a ``claude_p`` Opus rung pausing on quota
# walks to Opus over OpenRouter and returns its text.

_DEDUP_QUOTA_CHAIN = [
    {
        "transport": "claude_p",
        "model": "claude-opus-4-5",
        "placement": "cloud",
    },
    {
        "transport": "openai_compat",
        "model": "anthropic/claude-opus",
        "placement": "openrouter",
    },
]


def test_dedup_quota_paused_walks_to_openrouter_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``taproot:dedup`` arms the escape from its code default — the op row
    carries only a ``chain``, no ``quota_fallback`` key — so a quota-paused
    ``claude_p`` rung 0 dispatches the chain's next non-subscription rung
    and returns its text."""
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.setattr(
        "precis.utils.llm.live_config.op_override",
        lambda source: (
            {"chain": _DEDUP_QUOTA_CHAIN} if source == "taproot:dedup" else None
        ),
    )
    monkeypatch.setattr(router, "_quota_fallback_spent_usd", lambda _source: 0.0)
    # Host-independent: the claude rung's availability probe must not prune
    # it before the gate sees it (a claude-less host would skip rung 0).
    monkeypatch.setattr(
        router, "_drop_unavailable_rungs", lambda ladder, model: (ladder, [])
    )
    sub, openrouter = _Rec("subscription"), _Rec("openrouter opus")
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_P, sub)
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_COMPAT, openrouter)
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.delenv("PRECIS_SUMMARIZE_LLM_URL", raising=False)
    _serving(monkeypatch, served=False)
    gated: list[str] = []

    def gate(
        tier: Tier, *, transport: str, local: bool, bare: bool, **_kw: Any
    ) -> str | None:
        gated.append(transport)
        if transport == "claude_p":
            return "claude quota window exhausted — paused"
        return None

    monkeypatch.setattr("precis.budget.breaker.gate_tier", gate)
    monkeypatch.setattr("precis.utils.llm.admit.check_dispatch", lambda req, **kw: None)
    recorded = _capture_route_log(monkeypatch)

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="x", source="taproot:dedup"))

    assert out.text == "openrouter opus"
    assert out.error is None and out.paused is False
    assert sub.calls == [] and openrouter.calls == [("anthropic/claude-opus", None)]
    # Gated twice: the subscription rung tripped, then the fallback rung
    # was re-gated on the resource IT spends before dispatch.
    assert gated == ["claude_p", "openai_compat"]
    fb = recorded[0].features["quota_fallback"]
    assert fb["paused_rung"] == "claude_p"
    assert fb["transport"] == "openai_compat"
    assert fb["model"] == "anthropic/claude-opus"


def test_quota_fallback_env_cap_zero_disables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``PRECIS_LLM_QUOTA_FALLBACK_DAILY_USD=0`` turns the escape off outright
    — even with $0 recorded fallback spend, ``0 >= 0`` caps it."""
    agent, oss = _cast_quota_setup(
        monkeypatch, {"meditation": {"chain": _CAST_QUOTA_CHAIN}}
    )
    monkeypatch.setenv("PRECIS_LLM_QUOTA_FALLBACK_DAILY_USD", "0")
    monkeypatch.setattr(
        "precis.budget.breaker.gate_tier",
        lambda *a, **kw: "claude quota window exhausted — paused",
    )

    out = route(_cast_req())

    assert out.paused is True
    assert agent.calls == [] and oss.calls == []


def test_quota_fallback_spend_sums_priced_and_unpriced_rows(
    store: Any,
) -> None:
    """The cap's accounting reads real ``llm_call_log`` rows (no spend
    monkeypatch): a priced fallback call sums real dollars; a served but
    unmetered row counts the per-call estimate; local placement (priced,
    not billed), refused rows, other sources and yesterday's rows are
    excluded."""
    from precis import route_log
    from precis.budget import meter

    meter.bind_store(store)
    try:
        n = 0

        def log_row(
            cost: float | None,
            *,
            source: str = "meditation",
            placement: str = "cloud",
            errored: bool = False,
        ) -> str | None:
            # ``_write`` over ``record_call``: a failed insert must raise in
            # the test, not return ``None`` through the best-effort wrapper.
            # Unique request_text per row — rows share request_hash otherwise,
            # and a hash-keyed UPDATE would hit them all.
            nonlocal n
            n += 1
            return route_log._write(
                store,
                route_log.LlmCallRecord(
                    source=source,
                    tier="big",
                    transport="openai_tools",
                    model="m",
                    tools_needed=True,
                    request_text=f"q{n}",
                    response_text=f"a{n}",
                    cost_usd=cost,
                    turns_used=1,
                    duration_ms=1,
                    errored=errored,
                    error="boom" if errored else None,
                    data_parsed=False,
                    features={"quota_fallback": {"rung": "x"}},
                    placement=placement,
                ),
            )

        log_row(1.10)  # priced fallback call → 1.10
        log_row(None)  # served but unmetered → the unpriced estimate 0.25
        log_row(None, errored=True)  # refused/errored, spent nothing → 0
        log_row(5.00, placement="local")  # local = priced not billed → 0
        log_row(4.00, source="briefing")  # a different op → 0
        yesterday = log_row(4.00)  # outside today's UTC window → 0
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE llm_call_log SET ts = %s WHERE request_hash = %s",
                (datetime.now(UTC) - timedelta(days=2), yesterday),
            )
            conn.commit()

        assert router._quota_fallback_spent_usd("meditation") == pytest.approx(
            1.10 + 0.25
        )
    finally:
        meter.bind_store(None)


# ── budget degradation support (gr479851) ──────────────────────────────


def test_big_work_still_pauses_router_never_degrades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*a: object, **kw: object) -> AgentResult:
        raise AssertionError("provider must not run when the breaker trips")

    monkeypatch.setattr(router, "call_claude_agent", _boom)
    monkeypatch.setattr(
        "precis.budget.breaker.gate_tier",
        lambda *a, **kw: "budget: claude quota low — paused",
    )
    out = route(LlmRequest(tier=Tier.BIG, tools_needed=True, source="taproot"))
    assert out.paused is True
    assert out.text == ""


def test_served_local_rung_served_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("precis.utils.llm.local_serving.served_locally", lambda m: True)
    rungs = router._served_local_rung(
        LlmRequest(tier=Tier.BIG, tools_needed=True, placement="local", model="q")
    )
    assert len(rungs) == 1
    assert rungs[0].transport is Transport.OPENAI_TOOLS
    assert rungs[0].label == "local"
    assert rungs[0].model is None


def test_served_local_rung_unserved_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "precis.utils.llm.local_serving.served_locally", lambda m: False
    )
    assert (
        router._served_local_rung(
            LlmRequest(tier=Tier.BIG, tools_needed=True, placement="local", model="q")
        )
        == []
    )


def test_route_features_degraded_from() -> None:
    base = LlmRequest(tier=Tier.BIG, prompt="p")
    assert "degraded_from" not in router._route_features(base)
    deg = LlmRequest(tier=Tier.BIG, prompt="p", degraded_from="frontier")
    assert router._route_features(deg)["degraded_from"] == "frontier"


def test_failover_rung_max_tokens_applies_when_request_unpins_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rung's ``max_tokens`` fills an unpinned request cap — the knob a
    ``local`` rung needs so a reasoning model isn't starved by the local
    wire's 220-token summarizer default (2026-10-14)."""
    seen: list[int | None] = []

    def _record(req: LlmRequest, *, model: str) -> Any:
        seen.append(req.max_tokens)
        return _ok("ok")

    monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, _RunFn(_record))
    prov = FailoverProvider([Rung(Transport.LOCAL, model="m", max_tokens=1600)])
    out = prov.run(LlmRequest(tier=Tier.SMALL, prompt="x"), model="m")
    assert out.text == "ok"
    assert seen == [1600]


def test_failover_rung_max_tokens_loses_to_a_caller_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller-pinned ``req.max_tokens`` wins over the rung's — the cap is a
    correctness constraint the rung must not shrink."""
    seen: list[int | None] = []

    def _record(req: LlmRequest, *, model: str) -> Any:
        seen.append(req.max_tokens)
        return _ok("ok")

    monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, _RunFn(_record))
    prov = FailoverProvider([Rung(Transport.LOCAL, model="m", max_tokens=1600)])
    out = prov.run(LlmRequest(tier=Tier.SMALL, prompt="x", max_tokens=2000), model="m")
    assert out.text == "ok"
    assert seen == [2000]


@pytest.mark.parametrize("alias", ["summarizer", "rake-lemma"])
@pytest.mark.parametrize("transport", ["openai_compat", "openai_tools"])
def test_parse_chain_rungs_rejects_hosted_local_alias(
    alias: str, transport: str
) -> None:
    local = {"model": alias, "transport": "local"}
    rungs, bad = router.parse_chain_rungs([local])
    assert bad is None
    assert rungs[0].model == alias

    rungs, bad = router.parse_chain_rungs(
        [local, {"model": alias, "transport": transport}]
    )
    assert rungs == []
    assert bad == (f"pins a local-only model alias on {transport}", 1, alias)


def test_parse_chain_rungs_maps_max_tokens() -> None:
    rungs, bad = router.parse_chain_rungs(
        [{"transport": "local", "model": "m", "placement": "local", "max_tokens": 1600}]
    )
    assert bad is None
    assert rungs == [Rung(Transport.LOCAL, model="m", label="local", max_tokens=1600)]


def test_parse_chain_rungs_rejects_bad_max_tokens() -> None:
    for bad_val in (0, -5, "1600", 2.5, True):
        rungs, bad = router.parse_chain_rungs(
            [{"transport": "local", "model": "m", "max_tokens": bad_val}]
        )
        assert rungs == []
        assert bad is not None and "max_tokens" in bad[0]


def test_failover_rung_timeout_applies_and_loses_to_a_caller_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rung's ``timeout_s`` fills an unset request timeout (the cedar
    gpt-oss rung needs ~60 s, not the SMALL 30 s cap); a caller pin wins;
    a rung with none leaves the request untouched (gr489474)."""
    seen: list[float | None] = []

    def _record(req: LlmRequest, *, model: str) -> Any:
        seen.append(req.timeout_s)
        return _ok("ok")

    monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, _RunFn(_record))
    FailoverProvider([Rung(Transport.LOCAL, model="m", timeout_s=60.0)]).run(
        LlmRequest(tier=Tier.SMALL, prompt="x"), model="m"
    )
    FailoverProvider([Rung(Transport.LOCAL, model="m", timeout_s=60.0)]).run(
        LlmRequest(tier=Tier.SMALL, prompt="x", timeout_s=5.0), model="m"
    )
    FailoverProvider([Rung(Transport.LOCAL, model="m")]).run(
        LlmRequest(tier=Tier.SMALL, prompt="x"), model="m"
    )
    assert seen == [60.0, 5.0, None]


def test_dispatch_local_rung_timeout_beats_small_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end: a rung ``timeout_s`` of 60 reaches the local client past
    the SMALL-tier 30 s cap; a rung without one keeps the cap."""
    from precis.utils.llm.router import _SMALL_LOCAL_TIMEOUT_S

    seen: dict[str, object] = {}
    _local_capture_client(monkeypatch, seen)
    req = LlmRequest(tier=Tier.SMALL, prompt="x")
    FailoverProvider([Rung(Transport.LOCAL, model="m", timeout_s=60.0)]).run(
        req, model="m"
    )
    assert seen["timeout"] == 60.0
    FailoverProvider([Rung(Transport.LOCAL, model="m")]).run(req, model="m")
    assert seen["timeout"] == _SMALL_LOCAL_TIMEOUT_S


def test_parse_chain_rungs_maps_and_validates_timeout_s() -> None:
    rungs, bad = router.parse_chain_rungs(
        [{"transport": "local", "model": "m", "timeout_s": 60}]
    )
    assert bad is None
    assert rungs[0].timeout_s == 60.0
    for bad_val in (0, -5, "60", True):
        rungs, bad = router.parse_chain_rungs(
            [{"transport": "local", "model": "m", "timeout_s": bad_val}]
        )
        assert rungs == []
        assert bad is not None and "timeout_s" in bad[0]


def test_parse_chain_rungs_maps_and_validates_reasoning_effort() -> None:
    rungs, bad = router.parse_chain_rungs(
        [{"transport": "local", "model": "m", "reasoning_effort": "low"}]
    )
    assert bad is None and rungs[0].reasoning_effort == "low"
    rungs, bad = router.parse_chain_rungs([{"transport": "local", "model": "m"}])
    assert bad is None and rungs[0].reasoning_effort is None
    for bad_val in ("extreme", "", 1, True):
        rungs, bad = router.parse_chain_rungs(
            [{"transport": "local", "model": "m", "reasoning_effort": bad_val}]
        )
        assert rungs == []
        assert bad is not None and "reasoning_effort" in bad[0]


def test_local_rung_reasoning_effort_reaches_extra_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rung's reasoning_effort is sent as extra_body; a rung without one
    calls complete(messages) exactly as before (no extra_body kwarg)."""
    import precis.utils.llm.local_client as summ

    calls: list[dict[str, object]] = []

    class _FakeClient:
        def __init__(self, config: object) -> None:
            pass

        def complete(self, messages, **kwargs):
            calls.append(kwargs)
            return summ.LlmResult(text="ok", total_tokens=1)

    monkeypatch.setattr(summ, "LlmClient", _FakeClient)
    req = LlmRequest(tier=Tier.SMALL, prompt="x")
    FailoverProvider([Rung(Transport.LOCAL, model="m", reasoning_effort="low")]).run(
        req, model="m"
    )
    assert calls[-1] == {"extra_body": {"reasoning_effort": "low"}}
    FailoverProvider([Rung(Transport.LOCAL, model="m")]).run(req, model="m")
    assert calls[-1] == {}


def _empty_length(model: str = "m") -> LlmResult:
    return LlmResult(
        text="",
        cost_usd=None,
        turns_used=None,
        model=model,
        tier=Tier.SMALL,
        stop_reason="length",
    )


def test_failover_empty_length_completion_falls_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty completion with finish_reason=length is a rung failure, so the
    ladder moves to the next rung instead of returning ``""`` (gr489474)."""
    primary = _FakeProv(_empty_length())
    fallback = _FakeProv(_ok("answer"))
    monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, primary)
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_COMPAT, fallback)

    prov = FailoverProvider([Rung(Transport.LOCAL), Rung(Transport.OPENAI_COMPAT)])
    out = prov.run(LlmRequest(tier=Tier.SMALL, prompt="x", log_call=False), model="m")
    assert out.text == "answer"
    assert primary.calls == 1 and fallback.calls == 1


def test_failover_empty_stop_and_nonempty_length_are_not_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for text, stop in (("", "stop"), ("partial", "length")):
        res = LlmResult(
            text=text,
            cost_usd=None,
            turns_used=None,
            model="m",
            tier=Tier.SMALL,
            stop_reason=stop,
        )
        primary = _FakeProv(res)
        fallback = _FakeProv(_ok("answer"))
        monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, primary)
        monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_COMPAT, fallback)
        prov = FailoverProvider([Rung(Transport.LOCAL), Rung(Transport.OPENAI_COMPAT)])
        out = prov.run(
            LlmRequest(tier=Tier.SMALL, prompt="x", log_call=False), model="m"
        )
        assert out.text == text
        assert fallback.calls == 0


def test_failover_logs_each_failed_rung_to_the_call_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every rung the ladder walks past writes an errored llm_call_log row with
    its reason; the final result is left to ``route`` (no double row)."""
    recorded = _capture_route_log(monkeypatch)
    monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, _FakeProv(_err("boom")))
    monkeypatch.setitem(
        router._PROVIDERS, Transport.OPENAI_COMPAT, _FakeProv(_empty_length("g"))
    )
    monkeypatch.setitem(
        router._PROVIDERS, Transport.OPENAI_TOOLS, _FakeProv(_ok("fine"))
    )
    prov = FailoverProvider(
        [
            Rung(Transport.LOCAL),
            Rung(Transport.OPENAI_COMPAT),
            Rung(Transport.OPENAI_TOOLS),
        ]
    )
    out = prov.run(LlmRequest(tier=Tier.SMALL, prompt="x", source="s"), model="m")
    assert out.text == "fine"
    assert [(r.transport, r.errored) for r in recorded] == [
        ("local", True),
        ("openai_compat", True),
    ]
    assert recorded[0].error == "boom"
    assert "finish_reason=length" in (recorded[1].error or "")


def test_failover_does_not_log_the_last_failed_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _capture_route_log(monkeypatch)
    monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, _FakeProv(_err("a")))
    monkeypatch.setitem(
        router._PROVIDERS, Transport.OPENAI_COMPAT, _FakeProv(_err("b"))
    )
    prov = FailoverProvider([Rung(Transport.LOCAL), Rung(Transport.OPENAI_COMPAT)])
    out = prov.run(LlmRequest(tier=Tier.SMALL, prompt="x"), model="m")
    assert out.error == "b"
    assert [r.error for r in recorded] == ["a"]


# ── gr595543: attempts ledger — every logged row links to its run ────────
#
# A "run" is one route()/dispatch_async() invocation. Every llm_call_log
# row it writes — ladder rungs walked past, in-process retries, gate
# early-outs, the final outcome — carries the run's run_id and a 1-based
# attempt ordinal, so "small failed, big succeeded on the same run" is
# countable. Before this each dispatch row stood alone: escalation was
# invisible (gr576133's same-model retry left one row, not three).


def test_detached_failover_numbers_attempts_in_one_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ladder walked outside route() still groups its rung rows under one
    run_id (join-or-mint): ordinals in walk order, the rung label — the
    provider entry — stamped per row, superseded on every walked-past row."""
    recorded = _capture_route_log(monkeypatch)
    monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, _FakeProv(_err("a")))
    monkeypatch.setitem(
        router._PROVIDERS, Transport.OPENAI_COMPAT, _FakeProv(_err("b"))
    )
    monkeypatch.setitem(
        router._PROVIDERS, Transport.OPENAI_TOOLS, _FakeProv(_ok("fine"))
    )
    prov = router.FailoverProvider(
        [
            router.Rung(Transport.LOCAL, label="small-local"),
            router.Rung(Transport.OPENAI_COMPAT, label="hosted"),
            router.Rung(Transport.OPENAI_TOOLS),
        ]
    )
    out = prov.run(LlmRequest(tier=Tier.SMALL, prompt="x"), model="m")
    assert out.text == "fine"
    assert out.rung_label == "openai_tools"  # unlabelled rung → transport value
    assert [r.attempt for r in recorded] == [1, 2]
    assert {r.run_id for r in recorded} == {recorded[0].run_id}
    assert recorded[0].run_id is not None
    assert [r.features.get("rung") for r in recorded] == ["small-local", "hosted"]
    assert all(r.features.get("superseded") is True for r in recorded)


def test_route_links_escalation_attempts_to_one_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gripe's shape: rung 0 fails, the bigger rung wins — same run_id,
    attempt 2 for the win; a second route() call mints a different run."""
    recorded = _capture_route_log(monkeypatch)
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [
            router.Rung(Transport.LOCAL, label="small"),
            router.Rung(Transport.OPENAI_TOOLS, label="big"),
        ],
    )
    _stub_fenced_gates(monkeypatch)
    monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, _FakeProv(_err("down")))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, _FakeProv(_ok("up")))

    out = route(LlmRequest(tier=Tier.SMALL, prompt="x"))

    assert out.error is None and out.rung_label == "big"
    assert [r.attempt for r in recorded] == [1, 2]
    run_ids = {r.run_id for r in recorded}
    assert len(run_ids) == 1
    first_run = run_ids.pop()
    assert [r.features.get("rung") for r in recorded] == ["small", "big"]
    assert recorded[0].features.get("superseded") is True
    assert "superseded" not in recorded[1].features
    recorded.clear()
    route(LlmRequest(tier=Tier.SMALL, prompt="y"))
    assert recorded and all(r.run_id != first_run for r in recorded)


def test_small_lane_retries_log_each_attempt_in_one_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr576133 made visible: a rate-failed SMALL call retried in-process
    leaves one errored row per try — same run, next ordinal, same model —
    superseded on every try but the last."""
    recorded = _capture_route_log(monkeypatch)
    monkeypatch.setattr(router, "_retry_sleep", lambda _s: None)
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [router.Rung(Transport.LOCAL, label="oss")],
    )
    _stub_fenced_gates(monkeypatch)
    fails = _FakeProv(
        LlmResult(
            text="",
            cost_usd=None,
            turns_used=None,
            model="m",
            tier=Tier.SMALL,
            error="HTTP Error 429",
            reason_class="rate",
        )
    )
    monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, fails)

    out = route(LlmRequest(tier=Tier.SMALL, prompt="x"))

    assert out.error is not None
    assert fails.calls == router._retry_attempts()
    assert [r.attempt for r in recorded] == list(range(1, fails.calls + 1))
    assert len({r.run_id for r in recorded}) == 1
    assert all(r.model == "m" for r in recorded)
    assert [r.features.get("superseded") for r in recorded] == [
        *([True] * (fails.calls - 1)),
        None,
    ]


def test_run_scope_links_a_callers_attempt_sequence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller's own multi-route() sequence — a rejected answer's repair
    turns — joins one run via run_scope(): shared run_id, ascending
    ordinals; a call outside the scope mints its own run as before."""
    recorded = _capture_route_log(monkeypatch)
    _stub_fenced_gates(monkeypatch)
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [router.Rung(Transport.LOCAL, label="oss")],
    )
    monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, _FakeProv(_ok("a")))

    with router.run_scope() as run_id:
        route(LlmRequest(tier=Tier.SMALL, prompt="x"))
        route(LlmRequest(tier=Tier.SMALL, prompt="x"))
    route(LlmRequest(tier=Tier.SMALL, prompt="x"))

    assert [r.attempt for r in recorded] == [1, 2, 1]
    assert recorded[0].run_id == recorded[1].run_id == run_id
    assert recorded[2].run_id != run_id


def test_nested_route_mints_its_own_run_inside_run_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_scope is an attempt *sequence*, not ambient state: a route()
    inside a running call — the requirement judge inside a decision probe —
    still mints its own run instead of charging rows to the caller's."""
    recorded = _capture_route_log(monkeypatch)
    _stub_fenced_gates(monkeypatch)
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [router.Rung(Transport.LOCAL, label="oss")],
    )

    class _NestedProv:
        def run(self, req: LlmRequest, *, model: str) -> LlmResult:
            if req.prompt == "outer":
                route(LlmRequest(tier=Tier.SMALL, prompt="inner"))
            return _ok("outer")

    monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, _NestedProv())

    with router.run_scope() as run_id:
        route(LlmRequest(tier=Tier.SMALL, prompt="outer"))

    assert [r.attempt for r in recorded] == [1, 1]
    assert recorded[1].run_id == run_id  # the outer call's outcome row
    assert recorded[0].run_id != run_id  # the nested route minted its own


def test_gate_rejection_escalates_and_records_the_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """req.accept judges every attempt: rung 0's error-free reply is
    rejected — its row records gate_verdict/gate_reason, superseded — and
    the run escalates to rung 1: attempt 2 on the same run, verdict pass.
    This is the ledger's "the contract refused, the bigger rung answered"
    signal (review: callback-rejected attempts were invisible)."""
    recorded = _capture_route_log(monkeypatch)
    _stub_fenced_gates(monkeypatch)
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [
            router.Rung(Transport.LOCAL, label="small"),
            router.Rung(Transport.OPENAI_TOOLS, label="big"),
        ],
    )
    monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, _FakeProv(_ok("leak")))
    monkeypatch.setitem(
        router._PROVIDERS, Transport.OPENAI_TOOLS, _FakeProv(_ok("clean"))
    )

    out = route(
        LlmRequest(
            tier=Tier.SMALL,
            prompt="x",
            accept=lambda res: True if res.text == "clean" else "contract violation",
        )
    )

    assert out.text == "clean" and out.gate_verdict == "pass"
    assert [r.attempt for r in recorded] == [1, 2]
    assert len({r.run_id for r in recorded}) == 1
    assert recorded[0].features.get("gate_verdict") == "rejected"
    assert recorded[0].features.get("gate_reason") == "contract violation"
    assert recorded[0].features.get("superseded") is True
    assert recorded[1].features.get("gate_verdict") == "pass"
    assert "superseded" not in recorded[1].features


def test_gate_rejection_on_the_last_rung_surfaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A single-rung gated call that loses the contract returns the
    rejected result — the terminal verdict on attempt 1's row — not a
    silent error-free success the caller then re-detects."""
    recorded = _capture_route_log(monkeypatch)
    _stub_fenced_gates(monkeypatch)
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [router.Rung(Transport.LOCAL, label="oss")],
    )
    monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, _FakeProv(_ok("leak")))

    out = route(
        LlmRequest(
            tier=Tier.SMALL,
            prompt="x",
            accept=lambda res: "contract violation",
        )
    )

    assert out.error is None
    assert out.gate_verdict == "rejected"
    assert out.gate_reason == "contract violation"
    assert [r.attempt for r in recorded] == [1]
    assert recorded[0].features.get("gate_verdict") == "rejected"
    assert recorded[0].features.get("gate_reason") == "contract violation"
    assert "superseded" not in recorded[0].features


def test_retry_outcome_row_records_its_own_attempt_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The outcome row's duration_ms is the LAST attempt's wall clock —
    charging the run's whole retry window (failed tries + backoff) to it
    overstated the winning attempt's latency (gr595543 review)."""
    recorded = _capture_route_log(monkeypatch)
    clock = [0.0]
    monkeypatch.setattr(router.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        router, "_retry_sleep", lambda s: clock.__setitem__(0, clock[0] + s)
    )
    monkeypatch.setattr(router, "_retry_attempts", lambda: 3)
    monkeypatch.setattr(router.random, "random", lambda: 0.5)
    _stub_fenced_gates(monkeypatch)
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [router.Rung(Transport.LOCAL, label="oss")],
    )

    class _FlakyLocal:
        def __init__(self) -> None:
            self.calls = 0

        def run(self, req: LlmRequest, *, model: str) -> LlmResult:
            self.calls += 1
            clock[0] += 0.5  # each attempt takes 500 ms
            if self.calls == 1:
                return LlmResult(
                    text="",
                    cost_usd=None,
                    turns_used=None,
                    model=model,
                    tier=Tier.SMALL,
                    error="HTTP Error 429",
                    reason_class="rate",
                )
            return _ok("recovered", model=model)

    flaky = _FlakyLocal()
    monkeypatch.setitem(router._PROVIDERS, Transport.LOCAL, flaky)

    out = route(LlmRequest(tier=Tier.SMALL, prompt="x"))

    assert out.error is None and flaky.calls == 2
    # Total clock = 0.5 try + 2.0s backoff + 0.5 try. The outcome row's
    # duration is the last attempt's own 500 ms, not the run's 3000; the
    # superseded try's row carries its own 500 ms.
    assert [r.duration_ms for r in recorded] == [500, 500]


def test_failover_outcome_row_records_the_winning_rungs_wire_and_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr595543 review: a ladder walk's outcome row names the rung that
    ACTUALLY served it — the row's ``transport`` column and the winning
    attempt's own wall clock — not rung 0's transport nor the walk's whole
    span (a local rung 0 falling through to a hosted rung was attributed
    to the local wire at the full walk's latency, corrupting the
    per-provider suitability rows)."""
    recorded = _capture_route_log(monkeypatch)
    clock = [0.0]
    monkeypatch.setattr(router.time, "monotonic", lambda: clock[0])
    _stub_fenced_gates(monkeypatch)
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [
            router.Rung(Transport.LOCAL, label="small"),
            router.Rung(Transport.OPENAI_TOOLS, label="big"),
        ],
    )

    class _TimedProv:
        """A provider that burns ``ms`` of (fake) clock per call."""

        def __init__(self, ms: int, result: LlmResult) -> None:
            self._ms = ms
            self._result = result

        def run(self, req: LlmRequest, *, model: str) -> LlmResult:
            clock[0] += self._ms / 1000.0
            return self._result

    monkeypatch.setitem(
        router._PROVIDERS, Transport.LOCAL, _TimedProv(800, _err("down"))
    )
    monkeypatch.setitem(
        router._PROVIDERS, Transport.OPENAI_TOOLS, _TimedProv(300, _ok("up"))
    )

    out = route(LlmRequest(tier=Tier.SMALL, prompt="x"))

    assert out.error is None
    assert out.rung_transport is Transport.OPENAI_TOOLS
    assert out.attempt_ms == 300
    # Rung 0's superseded row: its own 800 ms on the local wire. The
    # outcome row: the winning rung's 300 ms on the hosted wire — not
    # 1100 ms on "local".
    assert [r.duration_ms for r in recorded] == [800, 300]
    assert [r.transport for r in recorded] == [
        Transport.LOCAL.value,
        Transport.OPENAI_TOOLS.value,
    ]
    assert [r.features.get("rung") for r in recorded] == ["small", "big"]


def test_retried_walk_superseded_row_charges_the_terminal_rungs_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr595543 review: when ``_run_with_retry`` retries a whole ladder
    walk (SMALL lane, a retryable class on the terminal rung), the
    superseded terminal-rung row it writes carries THAT attempt's own
    ``attempt_ms`` — never the walk's full span. The earlier rungs already
    wrote their own superseded rows inside ``provider.run``; charging the
    span would double-count them on every retry."""
    recorded = _capture_route_log(monkeypatch)
    clock = [0.0]
    monkeypatch.setattr(router.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(router, "_retry_sleep", lambda _s: None)
    monkeypatch.setattr(router, "_retry_attempts", lambda: 2)
    monkeypatch.setattr(router.random, "random", lambda: 0.5)
    _stub_fenced_gates(monkeypatch)
    monkeypatch.setattr(
        router,
        "resolve_chain",
        lambda *a, **kw: [
            router.Rung(Transport.LOCAL, label="small"),
            router.Rung(Transport.OPENAI_COMPAT, label="hosted"),
        ],
    )

    class _TimedProv:
        """A provider that burns ``ms`` of (fake) clock per call."""

        def __init__(self, ms: int, result: LlmResult) -> None:
            self._ms = ms
            self._result = result

        def run(self, req: LlmRequest, *, model: str) -> LlmResult:
            clock[0] += self._ms / 1000.0
            return self._result

    rate = LlmResult(
        text="",
        cost_usd=None,
        turns_used=None,
        model="m",
        tier=Tier.SMALL,
        error="HTTP Error 429",
        reason_class="rate",
    )
    monkeypatch.setitem(
        router._PROVIDERS, Transport.LOCAL, _TimedProv(800, _err("down"))
    )
    monkeypatch.setitem(
        router._PROVIDERS, Transport.OPENAI_COMPAT, _TimedProv(300, rate)
    )

    out = route(LlmRequest(tier=Tier.SMALL, prompt="x"))

    assert out.error is not None
    # Each walk: rung 0 (800 ms, superseded inside the ladder) then the
    # terminal rung (300 ms). attempts=2 runs the whole walk twice, so the
    # rows are [rung0, terminal] + [rung0, terminal-outcome]: the superseded
    # terminal rows charge 300 ms — the pre-fix span would log 1100.
    assert [r.duration_ms for r in recorded] == [800, 300, 800, 300]
    assert [r.features.get("rung") for r in recorded] == [
        "small",
        "hosted",
        "small",
        "hosted",
    ]
    assert [r.features.get("superseded") for r in recorded] == [
        True,
        True,
        True,
        None,
    ]
    assert [r.attempt for r in recorded] == [1, 2, 3, 4]
    assert len({r.run_id for r in recorded}) == 1


# ── gr500371: host-availability gate — skip rungs this host can't run ─────
#
# A host with no claude binary (alder) resolved its BIG chain to claude_p
# and every card_describe item failed "claude binary not found" in ~50 ms.
# route()/dispatch_async now drop a rung whose transport's binary, credential
# or endpoint is absent on THIS host — derived from the same probes the
# heartbeat's capability advertisement runs (never a hostname list) — and an
# emptied chain degrades to a paused result the pass defers on instead of
# failing each row.


def _path_without_claude(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``claude`` unresolvable: PATH to an empty dir, PRECIS_CLAUDE_BIN
    unset (the session fixture's fake-bin dir is replaced entirely)."""
    empty = tmp_path / "no-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.delenv("PRECIS_CLAUDE_BIN", raising=False)


def _path_with_stub_claude(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fake PATH carrying an executable ``claude`` stub — exercises the real
    ``shutil.which`` leg of the gate."""
    import stat

    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "claude"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.delenv("PRECIS_CLAUDE_BIN", raising=False)


def _no_claude_creds(monkeypatch: pytest.MonkeyPatch) -> None:
    """No claude credential resolves anywhere: no env vars, no vault, no
    ``~/.claude`` login — both legs of the credential probe deny."""
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(
        "precis.workers.capability_probe.claude_auth_present", lambda: False
    )
    monkeypatch.setattr("precis.secrets.get_secret", lambda name, **kw: None)


def test_route_prunes_claude_p_when_binary_missing(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gripe's shape: a single-rung claude_p chain on a claude-less host —
    paused degrade with a named reason, never a dispatch."""
    _path_without_claude(tmp_path, monkeypatch)

    def _boom(prompt: str, **kwargs: object) -> ClaudePResult:
        raise AssertionError("call_claude_p must not run on a claude-less host")

    monkeypatch.setattr(router, "call_claude_p", _boom)

    out = route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=False))

    assert out.paused is True
    assert out.cli_unavailable is True
    assert "no usable rung on this host" in (out.error or "")
    assert "claude" in (out.error or "")
    assert "binary" in (out.error or "")


def test_route_paused_degrade_raises_paused_dispatch_error(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """card_describe's seam: DispatchClient.complete surfaces the emptied
    chain as DispatchError(paused=True) — the pass defers the batch rather
    than failing every row."""
    _path_without_claude(tmp_path, monkeypatch)

    client = router.DispatchClient(tier=Tier.BIG)
    with pytest.raises(router.DispatchError) as exc:
        client.complete([{"role": "user", "content": "x"}])

    assert exc.value.paused is True


def test_route_advances_to_usable_rung_when_claude_missing(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mixed chain: the claude rung drops, the next rung runs — the call
    succeeds on the fallback instead of failing on a guaranteed-dead wire."""
    _path_without_claude(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda tier: [
            {
                "model": "claude-sonnet-5-5",
                "transport": "claude_p",
                "placement": "cloud",
            },
            {"model": "qwen-local", "transport": "local", "placement": "local"},
        ],
    )

    class _FakeClient:
        def __init__(self, config: object) -> None:
            self.model = getattr(config, "model", None)

        def complete(self, messages: list[dict[str, str]]) -> Any:
            return SimpleNamespace(text="local answered", total_tokens=3)

    monkeypatch.setattr("precis.utils.llm.local_client.LlmClient", _FakeClient)

    out = route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=False))

    assert out.error is None
    assert out.text == "local answered"
    assert out.placement == "local"


def test_route_claude_rung_kept_on_capable_host(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fake PATH with an executable claude + a resolvable credential → the
    rung is kept and the (monkeypatched) transport runs."""
    _path_with_stub_claude(tmp_path, monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok")

    def fake_p(prompt: str, **kwargs: object) -> ClaudePResult:
        return ClaudePResult(
            data={"ok": True}, raw_stdout='{"ok": true}', cost_usd=0.01
        )

    monkeypatch.setattr(router, "call_claude_p", fake_p)

    out = route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=False))

    assert out.error is None
    assert out.text == '{"ok": true}'


def test_route_prunes_claude_rung_when_no_credential(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Binary present but no OAuth token, API key, vault or ~/.claude login —
    the rung can't authenticate, so it's skipped rather than 401ing per call."""
    _path_with_stub_claude(tmp_path, monkeypatch)
    _no_claude_creds(monkeypatch)

    out = route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=False))

    assert out.paused is True
    assert out.cli_unavailable is True
    assert "credential" in (out.error or "")


def test_route_api_key_alone_keeps_nonbare_claude_rung(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The billed fallback: no OAuth token but ANTHROPIC_API_KEY resolves —
    prefer_oauth_over_api_key runs it, so the rung stays."""
    _path_with_stub_claude(tmp_path, monkeypatch)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setattr(
        "precis.workers.capability_probe.claude_auth_present", lambda: False
    )

    def fake_p(prompt: str, **kwargs: object) -> ClaudePResult:
        return ClaudePResult(
            data={"ok": True}, raw_stdout='{"ok": true}', cost_usd=0.01
        )

    monkeypatch.setattr(router, "call_claude_p", fake_p)

    out = route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=False))

    assert out.error is None


def test_route_prunes_bare_rung_without_api_key(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--bare skips keychain AND OAuth: only ANTHROPIC_API_KEY can auth it —
    none resolvable → the rung is skipped."""
    _path_with_stub_claude(tmp_path, monkeypatch)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok")
    monkeypatch.setattr(
        "precis.secrets.get_secret",
        lambda name, **kw: os.environ.get(name),
    )
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda tier: [
            {"model": "claude-sonnet-5-5", "transport": "claude_p", "bare": True},
        ],
    )

    out = route(LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=False))

    assert out.paused is True
    assert "ANTHROPIC_API_KEY" in (out.error or "")


def test_rung_unavailable_openai_tools_needs_base_url_or_serve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An openai_tools rung with no PRECIS_LLM_BASE_URL is usable only when a
    served_by slot can feed it — the two configured-offering checks."""
    from precis.utils.llm import local_serving as _local

    monkeypatch.delenv("PRECIS_LLM_BASE_URL", raising=False)
    monkeypatch.setattr(_local, "served_locally", lambda model: False)
    rung = Rung(Transport.OPENAI_TOOLS, model="qwen")
    assert "PRECIS_LLM_BASE_URL" in (router._rung_unavailable(rung, "qwen") or "")

    monkeypatch.setattr(_local, "served_locally", lambda model: True)
    assert router._rung_unavailable(rung, "qwen") is None


def test_rung_unavailable_openai_compat_listed_host_without_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A listed provider host (openrouter) with no resolvable key 401s every
    call — provable absence, so the rung is skipped. An unlisted self-hosted
    endpoint may take no key, so it's left alone."""
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setattr("precis.secrets.get_secret", lambda name, **kw: None)
    rung = Rung(Transport.OPENAI_COMPAT, model="deepseek")
    assert "API key" in (router._rung_unavailable(rung, "deepseek") or "")

    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "http://vllm.internal:8000/v1")
    assert router._rung_unavailable(rung, "deepseek") is None


def test_rung_unavailable_local_is_exempt(monkeypatch: pytest.MonkeyPatch) -> None:
    """LOCAL is never pruned here — the loopback's liveness is only knowable
    by calling it, and _skip_unserved_local_rung owns the dead-wire case."""
    rung = Rung(Transport.LOCAL, model="summarizer")
    assert router._rung_unavailable(rung, "summarizer") is None


# ── gr516941: gate early-outs leave an llm_call_log row ────────────────


def test_gate_breaker_trip_writes_route_log_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A breaker trip returns the paused result AND logs a row carrying the
    reason — before gr516941 a paused call left no llm_call_log trace at all."""
    monkeypatch.setattr(
        "precis.budget.breaker.gate_tier",
        lambda *a, **kw: "budget: daily cap $20.00 reached ($85.06 spent) — paused",
    )
    recorded = _capture_route_log(monkeypatch)

    out = route(LlmRequest(tier=Tier.FRONTIER, prompt="x", tools_needed=True))

    assert out.paused is True
    assert len(recorded) == 1
    rec = recorded[0]
    assert rec.errored is True
    assert rec.error == out.error
    # A claude-OAuth rung's trip is the quota class (see _trip_class).
    assert rec.reason_class == "quota" == out.reason_class
    assert rec.transport == Transport.CLAUDE_AGENT.value
    assert rec.features["paused"] is True
    assert rec.features["gated"] is True
    # A gate row is a lite row: NULL placement (nothing landed), no blobs.
    assert rec.placement is None
    assert rec.store_blobs is False
    assert rec.duration_ms is not None


def test_gate_breaker_trip_log_call_false_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``log_call=False`` batch pass stays unlogged — the gate-out row
    honours the same opt-out as a dispatched call."""
    monkeypatch.setattr(
        "precis.budget.breaker.gate_tier",
        lambda *a, **kw: "paused",
    )
    recorded = _capture_route_log(monkeypatch)

    out = route(LlmRequest(tier=Tier.FRONTIER, prompt="x", log_call=False))

    assert out.paused is True
    assert recorded == []


def test_gate_cloud_throttle_pause_writes_route_log_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cloud disabled + a cloud-only tier pauses and logs — transport names
    the rung the call was gated on even though no provider ran."""
    monkeypatch.setattr("precis.utils.llm.live_config.cloud_enabled", lambda: False)
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override", lambda _tier: None
    )
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    monkeypatch.delenv("PRECIS_LLM_BASE_URL", raising=False)
    recorded = _capture_route_log(monkeypatch)

    out = route(LlmRequest(tier=Tier.FRONTIER, prompt="x", tools_needed=True))

    assert out.paused is True
    assert len(recorded) == 1
    rec = recorded[0]
    assert rec.errored is True
    assert rec.reason_class == "budget"
    assert rec.transport == Transport.CLAUDE_AGENT.value
    assert rec.placement is None
    assert rec.placement_routed == "cloud"
    assert rec.features["paused"] is True
    assert rec.features["gated"] is True


def test_gate_admission_refusal_writes_route_log_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A window-admission refusal (error, not paused) is logged too — a
    refused call was as invisible as a paused one."""
    monkeypatch.setattr(
        "precis.utils.llm.admit.check_dispatch",
        lambda req, *, model, transport: "model window 8192 < prompt needs 20000",
    )
    recorded = _capture_route_log(monkeypatch)

    out = route(LlmRequest(tier=Tier.FRONTIER, prompt="x", tools_needed=True))

    assert out.error is not None and "8192" in out.error
    assert len(recorded) == 1
    rec = recorded[0]
    assert rec.errored is True
    assert rec.error == out.error
    assert rec.features["paused"] is False


def test_gate_saturated_slot_writes_route_log_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The all-local-slots-busy backoff leaves a ``rate``-class row naming
    the busy wire."""
    from precis.utils.llm import local_serving as ls

    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [
            {
                "placement": "local",
                "model": "qwen3-235b-a22b-2507",
                "transport": "openai_tools",
            }
        ],
    )
    monkeypatch.setattr(
        ls,
        "acquire",
        lambda model: ls.LocalSlot(
            host="h", resource=f"llm:{model}", reserved=False, paused=True
        ),
    )
    called = _FakeProv(_ok("should not run"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, called)
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    recorded = _capture_route_log(monkeypatch)

    out = route(
        LlmRequest(tier=Tier.BIG, prompt="x", tools_needed=True, placement="local")
    )

    assert out.paused is True
    assert called.calls == 0
    assert len(recorded) == 1
    rec = recorded[0]
    assert rec.errored is True
    assert rec.reason_class == "rate"
    # Nothing landed: NULL placement — a fabricated "cloud" would miscount
    # this as a local→cloud fallback in placement_share.
    assert rec.placement is None
    assert rec.placement_routed == "local"
    assert rec.features["paused"] is True
    assert rec.features["gated"] is True
    assert rec.store_blobs is False


def test_error_result_unparseable_quota_notice_is_a_quota_pause() -> None:
    """gr516941: a ``claude -p`` reply that IS the account-quota notice raises
    :class:`ClaudePUnparseableError` ("no parseable JSON block") — the router
    must classify it as a quota pause (free retry at the reset), not an
    unclassified parse error that respins the caller every poll."""
    from precis.utils.claude_p import ClaudePUnparseableError
    from precis.utils.llm.router import _error_result

    exc = ClaudePUnparseableError(
        "claude -p returned no parseable JSON block",
        stdout="You're out of extra usage · resets 3am (UTC)",
    )
    res = _error_result(exc, model="claude-opus-5-5", tier=Tier.FRONTIER)

    assert res.paused is True
    assert res.quota_exhausted is True
    assert res.reason_class == "quota"
    assert res.retry_at is not None
    assert res.error is not None and "quota" in res.error


def test_error_result_quota_notice_inside_json_envelope_is_a_quota_pause() -> None:
    """Same notice inside the CLI's ``--output-format json`` envelope — the
    check reads the reply payload, not the metering wrapper."""
    from precis.utils.claude_p import ClaudePUnparseableError
    from precis.utils.llm.router import _error_result

    notice = "Claude AI usage limit reached|1761000000"
    stdout = json.dumps({"type": "result", "result": notice, "total_cost_usd": 0.0})
    exc = ClaudePUnparseableError(
        "claude -p returned no parseable JSON block", stdout=stdout
    )
    res = _error_result(exc, model="claude-opus-5-5", tier=Tier.FRONTIER)

    assert res.paused is True
    assert res.quota_exhausted is True
    assert res.reason_class == "quota"


def test_error_result_unparseable_prose_is_not_a_quota_pause() -> None:
    """A genuine format flake — a long real answer quoting a quota phrase —
    stays an unclassified parse error, never a pause."""
    from precis.utils.claude_p import ClaudePUnparseableError
    from precis.utils.llm.router import _error_result

    prose = (
        "Here is the analysis you asked for. Some users hit your weekly "
        "limit and see a notice, but this answer keeps going with real "
        "content for several more sentences — enough of them that the "
        "whole-reply guard correctly refuses to swallow it as a pause."
    )
    assert len(prose) > 240  # past the quota-notice whole-reply cap
    exc = ClaudePUnparseableError(
        "claude -p returned no parseable JSON block", stdout=prose
    )
    res = _error_result(exc, model="claude-opus-5-5", tier=Tier.FRONTIER)

    assert res.paused is False
    assert res.quota_exhausted is False
    assert res.reason_class != "quota"
    assert res.error is not None and "no parseable JSON block" in res.error


def test_gate_emptied_chain_records_transport_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chain that resolves empty has no rung to name — the gate row logs
    transport NULL rather than a fabricated wire."""
    monkeypatch.setattr(router, "resolve_chain", lambda *a, **kw: [])
    recorded = _capture_route_log(monkeypatch)

    out = route(LlmRequest(tier=Tier.FRONTIER, prompt="x", tools_needed=True))

    assert out.paused is True
    assert len(recorded) == 1
    rec = recorded[0]
    assert rec.transport is None
    assert rec.placement is None
    assert rec.placement_routed is None
    assert rec.features["gated"] is True


def test_dispatch_async_gate_out_writes_gated_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The streaming path's breaker trip logs through ``_gate_result`` too —
    same gated lite row as the sync route()."""
    import asyncio

    from precis.utils.llm.router import dispatch_async

    monkeypatch.setattr(
        "precis.budget.breaker.gate_tier",
        lambda *a, **kw: "quota window exhausted — paused",
    )
    recorded = _capture_route_log(monkeypatch)

    async def on_event(evt: dict) -> None:
        pass

    out = asyncio.run(
        dispatch_async(
            LlmRequest(tier=Tier.BIG, prompt="hi", tools_needed=True, on_event=on_event)
        )
    )

    assert out.paused is True
    assert len(recorded) == 1
    rec = recorded[0]
    assert rec.errored is True
    assert rec.transport == Transport.CLAUDE_AGENT.value
    assert rec.placement is None
    assert rec.features["gated"] is True
    assert rec.store_blobs is False


def test_gate_refusal_retry_at_rides_the_paused_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pool-pacing trip is a GateRefusal naming when its pool opens: both
    route() and the streaming dispatch_async() put that instant on the
    paused result, and _classified keeps it over the class's default."""
    import asyncio

    from precis.budget.breaker import GateRefusal
    from precis.utils.llm.router import dispatch_async

    opens = datetime(2099, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(
        "precis.budget.breaker.gate_tier",
        lambda *a, **kw: GateRefusal(
            "budget: claude pool llm:claude-sub:7d is ahead", retry_at=opens
        ),
    )
    _capture_route_log(monkeypatch)

    async def on_event(evt: dict) -> None:
        pass

    synced = route(LlmRequest(tier=Tier.BIG, prompt="hi", tools_needed=True))
    streamed = asyncio.run(
        dispatch_async(
            LlmRequest(tier=Tier.BIG, prompt="hi", tools_needed=True, on_event=on_event)
        )
    )

    for out in (synced, streamed):
        assert out.paused is True
        assert out.reason_class == "quota"
        assert out.retry_at == opens
        assert (out.error or "").startswith("budget: claude pool llm:claude-sub:7d")


def test_error_result_is_error_envelope_without_quota_wording_not_paused() -> None:
    """gr516941 (Opus N1): an ``is_error`` envelope no longer classifies on
    the flag alone — an exit-0 "API Error: …" refusal is a transient, not a
    quota window, and stamping quota would pause every claude call for ~2h
    on a seconds-scale blip. The flag only *permits* the looser
    whole-reply wording check below."""
    from precis.utils.claude_p import ClaudePUnparseableError
    from precis.utils.llm.router import _error_result

    stdout = json.dumps(
        {
            "type": "result",
            "result": "API Error: request could not be served",
            "is_error": True,
        }
    )
    exc = ClaudePUnparseableError(
        "claude -p returned no parseable JSON block", stdout=stdout
    )
    res = _error_result(exc, model="claude-opus-5-5", tier=Tier.FRONTIER)

    assert res.paused is False
    assert res.quota_exhausted is False
    assert res.reason_class != "quota"
    assert res.error is not None and "no parseable JSON block" in res.error


def test_error_result_is_error_envelope_quota_wording_is_a_quota_pause() -> None:
    """… but ``is_error`` DOES open the looser whole-reply check: wording
    the strict pattern deliberately misses (the bare "usage limit" phrase,
    no reset clause — see ``QUOTA_STRICT_PATTERN``) still pauses as quota
    when the CLI self-flags the turn as an API-level refusal."""
    from precis.utils.claude_p import ClaudePUnparseableError
    from precis.utils.llm.router import _error_result

    stdout = json.dumps(
        {
            "type": "result",
            "result": "API Error: usage limit exceeded for this account",
            "is_error": True,
        }
    )
    exc = ClaudePUnparseableError(
        "claude -p returned no parseable JSON block", stdout=stdout
    )
    res = _error_result(exc, model="claude-opus-5-5", tier=Tier.FRONTIER)

    assert res.paused is True
    assert res.quota_exhausted is True
    assert res.reason_class == "quota"
    assert res.retry_at is not None
    assert res.error is not None and "account quota exhausted" in res.error


def test_error_result_short_usage_limit_prose_is_not_a_quota_pause() -> None:
    """gr516941 review: a short reply merely containing the bare phrase
    "usage limit" must NOT classify — a datasheet/judge answer can quote it,
    and a false positive stamps the fleet-wide quota snapshot."""
    from precis.utils.claude_p import ClaudePUnparseableError
    from precis.utils.llm.router import _error_result

    exc = ClaudePUnparseableError(
        "claude -p returned no parseable JSON block",
        stdout="I could not find the usage limit in this datasheet.",
    )
    res = _error_result(exc, model="claude-opus-5-5", tier=Tier.FRONTIER)

    assert res.paused is False
    assert res.quota_exhausted is False
    assert res.reason_class != "quota"
    assert res.error is not None and "no parseable JSON block" in res.error


def test_error_result_non_unparseable_error_never_classifies_quota() -> None:
    """Only ``ClaudePUnparseableError`` gets the quota look — a non-zero exit
    whose stderr-adjacent stdout happens to carry a notice stays a plain
    error (the process DID fail; the wording is not a clean reply)."""
    from precis.utils.claude_p import ClaudePError
    from precis.utils.llm.router import _error_result

    exc = ClaudePError(
        "claude -p exited 1: boom",
        stdout="You're out of extra usage · resets 3am (UTC)",
        stderr="",
        returncode=1,
    )
    res = _error_result(exc, model="claude-opus-5-5", tier=Tier.FRONTIER)

    assert res.quota_exhausted is False
    assert res.reason_class != "quota"
    assert res.error == "claude -p exited 1: boom"


def test_route_unparseable_quota_reply_stamps_quota_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Route-level: an unparseable ``claude -p`` reply that is the quota
    notice classifies as quota AND triggers ``_react_to_quota`` — the fleet
    stamp that pauses the next call at the gate instead of respraying."""
    from precis.utils.claude_p import ClaudePUnparseableError

    def boom(prompt: str, **kwargs: object) -> ClaudePResult:
        raise ClaudePUnparseableError(
            "claude -p returned no parseable JSON block",
            stdout=json.dumps(
                {
                    "type": "result",
                    "result": "You're out of extra usage · resets 3am (UTC)",
                    "total_cost_usd": 0.0,
                }
            ),
        )

    monkeypatch.setattr(router, "call_claude_p", boom)
    stamped: list[tuple[object, object, object]] = []
    monkeypatch.setattr(
        router,
        "_react_to_quota",
        lambda result, *, transport, bare: stamped.append(
            (result.reason_class, transport, bare)
        ),
    )

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="x"))

    assert out.paused is True
    assert out.reason_class == "quota"
    assert stamped == [("quota", Transport.CLAUDE_P, False)]


# ── gr543828: claude_p parse failures keep a cause, usage and a reply head ──


def test_error_result_unparseable_keeps_envelope_cost_and_tokens() -> None:
    """A ``claude -p`` call that fails JSON extraction still reports the
    envelope's spend — ``cost_usd``/``output_tokens`` must not be NULL,
    and ``text`` is the reply, not the metering wrapper (gr543828)."""
    from precis.utils.claude_p import ClaudePUnparseableError
    from precis.utils.llm.router import _error_result

    stdout = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "Here is your description — no JSON.",
            "total_cost_usd": 0.0123,
            "usage": {
                "input_tokens": 1234,
                "output_tokens": 56,
                "cache_read_input_tokens": 700,
                "cache_creation_input_tokens": 80,
            },
        }
    )
    exc = ClaudePUnparseableError(
        "claude -p returned no parseable JSON block",
        stdout=stdout,
        reply="Here is your description — no JSON.",
        cost_usd=0.0123,
        usage={
            "input_tokens": 1234,
            "output_tokens": 56,
            "cache_read_tokens": 700,
            "cache_creation_tokens": 80,
        },
        is_error=False,
        subtype="success",
    )
    res = _error_result(exc, model="claude-sonnet-4-5", tier=Tier.BIG)

    assert res.reason_class == "unparseable"
    assert res.cost_usd == 0.0123
    assert res.input_tokens == 1234
    assert res.output_tokens == 56
    assert res.cache_read_tokens == 700
    assert res.cache_creation_tokens == 80
    assert res.text == "Here is your description — no JSON."
    assert res.error is not None and "no parseable JSON block" in res.error
    assert "envelope subtype=success" in res.error


def test_error_result_unparseable_bare_exc_unwraps_stdout_telemetry() -> None:
    """A bare-constructed error (no captured fields) re-unwraps stdout —
    cost/tokens/class land the same way."""
    from precis.utils.claude_p import ClaudePUnparseableError
    from precis.utils.llm.router import _error_result

    stdout = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "result": "prose, no JSON",
            "total_cost_usd": 0.02,
            "usage": {"input_tokens": 9, "output_tokens": 8},
        }
    )
    exc = ClaudePUnparseableError(
        "claude -p returned no parseable JSON block", stdout=stdout
    )
    res = _error_result(exc, model="claude-sonnet-4-5", tier=Tier.BIG)

    assert res.reason_class == "unparseable"
    assert res.cost_usd == 0.02
    assert res.output_tokens == 8
    assert res.text == "prose, no JSON"


def test_error_result_max_budget_subtype_is_a_budget_stop() -> None:
    """``error_max_budget_usd`` — the call hit its own ``--max-budget-usd``
    cap — classifies as the spend stop it is, not a format flake."""
    from precis.utils.claude_p import ClaudePUnparseableError
    from precis.utils.llm.router import _error_result

    exc = ClaudePUnparseableError(
        "claude -p returned no parseable JSON block",
        stdout="",
        reply="Reached your specified limit of $2.00 USD.",
        is_error=True,
        subtype="error_max_budget_usd",
    )
    res = _error_result(exc, model="claude-sonnet-4-5", tier=Tier.BIG)

    assert res.reason_class == "budget"
    assert res.retry_at is not None
    assert res.paused is False


def test_error_result_is_error_refusal_is_transport_class() -> None:
    """A non-quota ``is_error`` envelope is the CLI's own refusal — the
    wire, not a model format flake — so it classes ``transport``."""
    from precis.utils.claude_p import ClaudePUnparseableError
    from precis.utils.llm.router import _error_result

    exc = ClaudePUnparseableError(
        "claude -p returned no parseable JSON block",
        stdout="",
        reply="API Error: request could not be served",
        is_error=True,
        subtype="error_during_execution",
    )
    res = _error_result(exc, model="claude-sonnet-4-5", tier=Tier.BIG)

    assert res.reason_class == "transport"
    assert res.retry_at is not None
    assert res.quota_exhausted is False


def test_error_result_null_result_envelope_unwraps_to_transport() -> None:
    """gr570522: a ``result: null`` ``is_error`` envelope — a bare-
    constructed error's stdout — unwraps on the metering-key discriminant
    (not on a string ``result``), so the flags still classify it
    ``transport``, not ``unparseable``."""
    from precis.utils.claude_p import ClaudePUnparseableError
    from precis.utils.llm.router import _error_result

    stdout = json.dumps(
        {
            "type": "result",
            "subtype": "error_during_execution",
            "is_error": True,
            "result": None,
            "num_turns": 1,
            "duration_ms": 5,
            "total_cost_usd": 0.02,
        }
    )
    exc = ClaudePUnparseableError(
        "claude -p returned no parseable JSON block", stdout=stdout
    )
    res = _error_result(exc, model="claude-sonnet-5-5", tier=Tier.BIG)

    assert res.reason_class == "transport"
    assert res.cost_usd == 0.02
    assert (
        res.error is not None and "envelope subtype=error_during_execution" in res.error
    )


def test_error_result_clean_success_envelope_stays_unparseable() -> None:
    """The complement: a clean ``success`` envelope whose ``result`` never
    arrived parseable IS the format flake — ``unparseable``, fall-through."""
    from precis.utils.claude_p import ClaudePUnparseableError
    from precis.utils.llm.router import _error_result

    stdout = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": None,
            "num_turns": 1,
            "duration_ms": 5,
            "total_cost_usd": 0.02,
        }
    )
    exc = ClaudePUnparseableError(
        "claude -p returned no parseable JSON block", stdout=stdout
    )
    res = _error_result(exc, model="claude-sonnet-5-5", tier=Tier.BIG)

    assert res.reason_class == "unparseable"


def test_route_unparseable_row_has_class_usage_and_reply_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Route-level: the logged error row carries ``reason_class``, the
    envelope's cost/tokens, and a scrubbed head of the reply — the next
    diagnosis needs no code read (gr543828)."""
    from precis.utils.claude_p import ClaudePUnparseableError

    reply = "No JSON here — the structure is a layered oxide with..." * 4

    def boom(prompt: str, **kwargs: object) -> ClaudePResult:
        raise ClaudePUnparseableError(
            "claude -p returned no parseable JSON block",
            stdout="",
            reply=reply,
            cost_usd=0.011,
            usage={
                "input_tokens": 900,
                "output_tokens": 61,
                "cache_read_tokens": None,
                "cache_creation_tokens": None,
            },
            is_error=False,
            subtype="success",
        )

    monkeypatch.setattr(router, "call_claude_p", boom)
    recorded = _capture_route_log(monkeypatch)

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="x"))

    assert out.error is not None
    assert len(recorded) == 1
    rec = recorded[0]
    assert rec.errored is True
    assert rec.reason_class == "unparseable"
    assert rec.features["reason_class"] == "unparseable"
    assert rec.cost_usd == 0.011
    assert rec.output_tokens == 61
    assert rec.features["reply_head"] == reply[:300]


def test_failover_unparseable_rung_logs_one_error_then_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The two-rows-per-call shape, pinned: a failed rung-0 attempt logs
    exactly ONE error row (its class, usage and reply head filled), then
    the winning rung's row lands clean — no spurious error on the second
    call (gr543828)."""
    from precis.utils.claude_p import ClaudePUnparseableError

    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [
            {"placement": "cloud", "model": "m-rung0", "transport": "claude_p"},
            {"placement": "cloud", "model": "m-rung1", "transport": "claude_p"},
        ],
    )
    calls = {"n": 0}

    def flaky(prompt: str, **kwargs: object) -> ClaudePResult:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ClaudePUnparseableError(
                "claude -p returned no parseable JSON block",
                reply="prose, no JSON",
                cost_usd=0.01,
                usage={
                    "input_tokens": 10,
                    "output_tokens": 42,
                    "cache_read_tokens": None,
                    "cache_creation_tokens": None,
                },
                is_error=False,
                subtype="success",
            )
        return ClaudePResult(data={"ok": True}, raw_stdout="", cost_usd=0.02, text="ok")

    monkeypatch.setattr(router, "call_claude_p", flaky)
    recorded = _capture_route_log(monkeypatch)

    out = route(LlmRequest(tier=Tier.BIG, prompt="x"))

    assert out.error is None
    assert calls["n"] == 2
    assert len(recorded) == 2
    err, ok = recorded
    assert err.errored is True
    assert err.model == "m-rung0"
    assert err.reason_class == "unparseable"
    assert err.cost_usd == 0.01
    assert err.output_tokens == 42
    assert "prose, no JSON" in err.features["reply_head"]
    assert ok.errored is False
    assert ok.model == "m-rung1"
    assert "reply_head" not in ok.features


# ── named provider profiles (llm.profiles, gr543825) ────────────────────


def _set_profiles(monkeypatch: pytest.MonkeyPatch, profiles: dict) -> None:
    monkeypatch.setenv("PRECIS_LLM_PROFILES", json.dumps(profiles))


def _profile_fakes(
    monkeypatch: pytest.MonkeyPatch, seen: list[dict[str, object]]
) -> None:
    """Wire the hosted-OSS dispatch path to a scripted FakeClient: each
    LlmClient construction records (url, api_key, model); ``complete``
    raises OSError on the 'alpha' endpoint so a chain falls through."""
    import precis.secrets as secrets
    import precis.utils.llm.local_client as summ

    class FakeClient:
        def __init__(self, config: object, **kw: object) -> None:
            seen.append(
                {
                    "url": getattr(config, "url", None),
                    "api_key": getattr(config, "api_key", None),
                    "model": getattr(config, "model", None),
                }
            )

        def complete(
            self, messages: list[dict[str, str]], **_kw: object
        ) -> _FakeOpenAI:
            if seen[-1]["url"] == "https://alpha.example.invalid/v1":
                raise OSError("connection refused")
            return _FakeOpenAI(text="ok", total_tokens=5)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.setattr(
        secrets,
        "get_secret",
        lambda name, **kw: {
            "ALPHA_LLM_KEY": "sk-alpha",
            "BETA_LLM_KEY": "sk-beta",
            "SUB_LLM_KEY": "sk-sub",
            "PAID_LLM_KEY": "sk-paid",
        }.get(name),
    )
    # gr586613: a profile key only reaches hosts on its code allowlist —
    # register the suite's fake providers so these profiles stay live.
    for ref, host in (
        ("ALPHA_LLM_KEY", "alpha.example.invalid"),
        ("BETA_LLM_KEY", "beta.example.invalid"),
        ("SUB_LLM_KEY", "sub.example.invalid"),
        ("PAID_LLM_KEY", "paid.example.invalid"),
    ):
        monkeypatch.setitem(router._PROFILE_KEY_HOST_ALLOWLISTS, ref, frozenset({host}))


def test_chain_mixes_two_hosted_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    """One chain routes two hosted providers: each profiled rung dispatches
    at its own base_url authed by its own api_key_ref — the process-wide
    PRECIS_LLM_BASE_URL stays unset to prove the profile supplies the
    endpoint."""
    _set_profiles(
        monkeypatch,
        {
            "alpha": {
                "base_url": "https://alpha.example.invalid/v1",
                "api_key_ref": "ALPHA_LLM_KEY",
                "kind": "metered",
            },
            "beta": {
                "base_url": "https://beta.example.invalid/v1",
                "api_key_ref": "BETA_LLM_KEY",
                "kind": "metered",
            },
        },
    )
    seen: list[dict[str, object]] = []
    _profile_fakes(monkeypatch, seen)
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [
            {"transport": "openai_compat", "model": "model-a", "profile": "alpha"},
            {"transport": "openai_compat", "model": "model-b", "profile": "beta"},
        ],
    )
    monkeypatch.delenv("PRECIS_LLM_BASE_URL", raising=False)

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="judge this"))

    assert out.error is None
    assert out.text == "ok"
    # rung 0 (alpha) failed the wire; rung 1 (beta) answered — each at its
    # own url, with its own key and pinned model.
    assert [c["url"] for c in seen] == [
        "https://alpha.example.invalid/v1",
        "https://beta.example.invalid/v1",
    ]
    assert [c["api_key"] for c in seen] == ["sk-alpha", "sk-beta"]
    assert [c["model"] for c in seen] == ["model-a", "model-b"]


def test_chain_rung_without_profile_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance pin: a rung naming no profile behaves exactly as today —
    env base url + the host-keyed vault key — and ``Rung.profile`` is None."""
    import precis.secrets as secrets
    import precis.utils.llm.local_client as summ

    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    rungs, bad = router.parse_chain_rungs(
        [{"transport": "openai_compat", "model": "m"}]
    )
    assert bad is None
    assert rungs[0].profile is None

    seen: list[dict[str, object]] = []

    class FakeClient:
        def __init__(self, config: object) -> None:
            seen.append(
                {
                    "url": getattr(config, "url", None),
                    "api_key": getattr(config, "api_key", None),
                }
            )

        def complete(self, messages: list[dict[str, str]]) -> _FakeOpenAI:
            return _FakeOpenAI(text="oss out", total_tokens=7)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)
    monkeypatch.setattr(secrets, "get_secret", lambda name, **kw: "sk-env")
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [{"transport": "openai_compat", "model": "m"}],
    )

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="x"))

    assert out.error is None
    assert seen[0]["url"] == "https://openrouter.ai/api/v1"
    assert seen[0]["api_key"] == "sk-env"


def _subscription_chain() -> list[dict[str, object]]:
    return [
        {"transport": "openai_compat", "model": "sub-model", "profile": "sub"},
        {"transport": "openai_compat", "model": "paid-model", "profile": "paid"},
    ]


def _subscription_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_profiles(
        monkeypatch,
        {
            "sub": {
                "base_url": "https://sub.example.invalid/v1",
                "api_key_ref": "SUB_LLM_KEY",
                "kind": "subscription",
                "cap": {"calls": 1, "window_s": 3600},
            },
            "paid": {
                "base_url": "https://paid.example.invalid/v1",
                "api_key_ref": "PAID_LLM_KEY",
                "kind": "metered",
            },
        },
    )


@pytest.fixture
def _drop_sub_cap_pools(store: Any) -> Any:
    """The ``sub`` profile's cap rows are inserted, never seeded, into a
    table the suite never truncates — delete them on both sides."""

    def drop() -> None:
        with store.pool.connection() as conn:
            conn.execute(
                "DELETE FROM external_rate_limits WHERE provider LIKE %s",
                ("llm:sub:%",),
            )

    drop()
    yield
    drop()


@pytest.mark.usefixtures("_drop_sub_cap_pools")
def test_subscription_cap_exhaustion_falls_through(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, store: Any
) -> None:
    """A subscription profile whose window cap is spent skips its rung with
    a logged ``subscription_cap`` reason — the chain walks to the next rung
    without pausing it, and the skip itself is a route-log row. The cap is
    counted in the pool ledger (``llm:sub:calls``), not in process memory."""
    from precis.utils.llm.accounts import list_pools

    _subscription_profiles(monkeypatch)
    seen: list[dict[str, object]] = []
    _profile_fakes(monkeypatch, seen)
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: _subscription_chain(),
    )
    monkeypatch.delenv("PRECIS_LLM_BASE_URL", raising=False)
    monkeypatch.setattr("precis.budget.meter.active_store", lambda: store)
    recorded = _capture_route_log(monkeypatch)

    first = route(LlmRequest(tier=Tier.MEDIUM, prompt="x"))
    assert first.error is None
    assert seen[-1]["url"] == "https://sub.example.invalid/v1"
    pools = {p.provider: p for p in list_pools(store)}
    assert pools["llm:sub:calls"].used_reported == 1
    assert pools["llm:sub:calls"].limit_reported == 1
    # The cap bounds calls only, so no tokens row is metered.
    assert "llm:sub:tokens" not in pools

    import logging as _logging

    with caplog.at_level(_logging.WARNING, logger="precis.utils.llm.router"):
        second = route(LlmRequest(tier=Tier.MEDIUM, prompt="x"))

    assert second.error is None
    # The cap (1 call/3600s) skipped the sub rung with NO wire call — the
    # only new dispatch is the metered fallback.
    assert seen[-1]["url"] == "https://paid.example.invalid/v1"
    assert any("subscription_cap" in r.message for r in caplog.records)
    skipped = recorded[-2]
    assert skipped.reason_class == "subscription_cap"
    assert skipped.features["profile"] == "sub"
    assert "window cap" in (skipped.error or "")


@pytest.mark.parametrize(
    "req_kwargs",
    [
        {"tier": Tier.SMALL},
        {"tier": Tier.MEDIUM, "source": "card_describe"},
        {"tier": Tier.MEDIUM, "source": "card_describe:figures"},
        {"tier": Tier.MEDIUM, "source": "gen_abstract"},
        {"tier": Tier.MEDIUM, "work_class": "chunk_keywords"},
    ],
    ids=[
        "small-tier",
        "bulk-source",
        "bulk-source-prefix",
        "bulk-source-gen-abstract",
        "bulk-work-class",
    ],
)
def test_subscription_rung_refuses_bulk_work(
    monkeypatch: pytest.MonkeyPatch, req_kwargs: dict[str, Any]
) -> None:
    """The bulk guard skips a subscription rung on SMALL traffic and on any
    bulk purpose — ``subscription_bulk_refused``, then the chain walks on."""
    _subscription_profiles(monkeypatch)
    seen: list[dict[str, object]] = []
    _profile_fakes(monkeypatch, seen)
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: _subscription_chain(),
    )
    monkeypatch.delenv("PRECIS_LLM_BASE_URL", raising=False)
    recorded = _capture_route_log(monkeypatch)

    out = route(LlmRequest(prompt="x", **req_kwargs))

    assert out.error is None
    assert seen[-1]["url"] == "https://paid.example.invalid/v1"
    skipped = recorded[-2]
    assert skipped.reason_class == "subscription_bulk_refused"
    assert skipped.features["profile"] == "sub"


def test_profile_key_never_reaches_logs_or_errors(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The api_key VALUE resolves at call time into the client config — it
    must never appear in a log record, a route-log row, or an error."""
    import logging as _logging

    secret = "sk-secret-zzz-9"
    _set_profiles(
        monkeypatch,
        {
            "alpha": {
                "base_url": "https://alpha.example.invalid/v1",
                "api_key_ref": "ALPHA_LLM_KEY",
                "kind": "metered",
            }
        },
    )
    import precis.secrets as secrets
    import precis.utils.llm.local_client as summ

    seen: dict[str, object] = {}

    class FailingClient:
        def __init__(self, config: object, **kw: object) -> None:
            seen["api_key"] = getattr(config, "api_key", None)

        def complete(
            self, messages: list[dict[str, str]], **_kw: object
        ) -> _FakeOpenAI:
            raise OSError("boom")

    monkeypatch.setattr(summ, "LlmClient", FailingClient)
    monkeypatch.setattr(secrets, "get_secret", lambda name, **kw: secret)
    monkeypatch.setitem(
        router._PROFILE_KEY_HOST_ALLOWLISTS,
        "ALPHA_LLM_KEY",
        frozenset({"alpha.example.invalid"}),
    )
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [
            {"transport": "openai_compat", "model": "m", "profile": "alpha"}
        ],
    )
    monkeypatch.delenv("PRECIS_LLM_BASE_URL", raising=False)
    recorded = _capture_route_log(monkeypatch)

    with caplog.at_level(_logging.DEBUG):
        out = route(LlmRequest(tier=Tier.MEDIUM, prompt="x"))

    assert seen["api_key"] == secret  # the wire got it — the test is real
    haystack = [out.error or ""]
    haystack += [r.getMessage() for r in caplog.records]
    for rec in recorded:
        haystack += [
            rec.error or "",
            rec.request_text,
            rec.response_text,
            json.dumps(rec.features),
        ]
    assert all(secret not in blob for blob in haystack)


def test_resolve_profile_parses_env_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The env table resolves into ProviderProfile entries; unknown and
    malformed names degrade to None rather than raising."""
    _set_profiles(
        monkeypatch,
        {
            "alpha": {
                "base_url": "https://alpha.example.invalid/v1",
                "api_key_ref": "ALPHA_LLM_KEY",
                "kind": "subscription",
                "cap": {"calls": 3, "tokens": 900, "window_s": 60},
            },
            "broken": {"base_url": "not-a-url"},
        },
    )
    p = router.resolve_profile("alpha")
    assert p is not None
    assert p.base_url == "https://alpha.example.invalid/v1"
    assert p.api_key_ref == "ALPHA_LLM_KEY"
    assert p.kind == "subscription"
    assert p.cap is not None and p.cap.calls == 3 and p.cap.window_s == 60.0
    assert router.resolve_profile("missing") is None
    assert router.resolve_profile("broken") is None
    assert router.resolve_profile(None) is None


def test_resolve_profile_drops_capped_profile_with_unkeyable_name(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A capped profile's name keys its cap pools (llm:<name>:calls), so a
    name outside [a-z0-9-]+ drops the profile with a warning; the same
    name without a cap still resolves."""
    entry = {
        "base_url": "https://alpha.example.invalid/v1",
        "api_key_ref": "ALPHA_LLM_KEY",
        "kind": "subscription",
    }
    _set_profiles(
        monkeypatch,
        {
            "Alpha_1": {**entry, "cap": {"calls": 3, "window_s": 60}},
            "Beta_1": entry,
        },
    )
    with caplog.at_level("WARNING", logger="precis.utils.llm.router"):
        assert router.resolve_profile("Alpha_1") is None
    assert any("[a-z0-9-]+" in r.getMessage() for r in caplog.records)
    assert router.resolve_profile("Beta_1") is not None


def test_resolve_profile_ops_empty_is_not_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``ops`` keeps absent-vs-empty distinct: no key ⇒ ``None`` (no op
    gate); ``"ops": []`` ⇒ an empty frozenset (an allowlist that serves
    nothing — the Kimi default)."""
    _set_profiles(
        monkeypatch,
        {
            "ungated": {
                "base_url": "https://a.example.invalid/v1",
                "kind": "subscription",
            },
            "empty": {
                "base_url": "https://b.example.invalid/v1",
                "kind": "subscription",
                "ops": [],
            },
            "listed": {
                "base_url": "https://c.example.invalid/v1",
                "kind": "subscription",
                "ops": ["plan_tick"],
            },
        },
    )
    ungated = router.resolve_profile("ungated")
    empty = router.resolve_profile("empty")
    listed = router.resolve_profile("listed")
    assert ungated is not None and ungated.ops is None
    assert empty is not None and empty.ops == frozenset()
    assert listed is not None and listed.ops == frozenset({"plan_tick"})


# ── gr586613: a profile's api_key_ref never leaves its host allowlist ──


def _profile_wire_fakes(
    monkeypatch: pytest.MonkeyPatch, seen: list[dict[str, object]]
) -> list[str]:
    """Fake the hosted wire AND count secret reads: every LlmClient build
    lands in ``seen``; the returned list accumulates each ``get_secret``
    name resolved — a refusal test asserts both stay empty."""
    import precis.secrets as secrets
    import precis.utils.llm.local_client as summ

    resolved: list[str] = []

    class FakeClient:
        def __init__(self, config: object, **kw: object) -> None:
            seen.append(
                {
                    "url": getattr(config, "url", None),
                    "api_key": getattr(config, "api_key", None),
                }
            )

        def complete(
            self, messages: list[dict[str, str]], **_kw: object
        ) -> _FakeOpenAI:
            return _FakeOpenAI(text="ok", total_tokens=5)

    monkeypatch.setattr(summ, "LlmClient", FakeClient)

    def _get_secret(name: str, **kw: object) -> str:
        resolved.append(name)
        return f"sk-{name.lower()}"

    monkeypatch.setattr(secrets, "get_secret", _get_secret)
    return resolved


@pytest.mark.parametrize(
    ("api_key_ref", "base_url"),
    [
        ("OPENROUTER_API_KEY", "https://openrouter.ai/api/v1"),
        ("OPENROUTER_API_KEY", "https://eu.openrouter.ai/api/v1"),
        ("OPENROUTER_API_KEY", "https://openrouter.ai:443/api/v1"),
        ("DEEPINFRA_API_KEY", "https://api.deepinfra.com/v1/openai"),
        ("GROQ_API_KEY", "https://api.groq.com/openai/v1"),
        ("CEREBRAS_API_KEY", "https://api.cerebras.ai/v1"),
        ("OPENAI_API_KEY", "https://api.openai.com/v1"),
        ("KIMI_CODE_API_KEY", "https://api.kimi.ai/coding/v1"),
        ("KIMI_CODE_API_KEY", "https://api.kimi.com/coding/v1"),
    ],
    ids=[
        "openrouter",
        "openrouter-eu",
        "openrouter-explicit-443",
        "deepinfra",
        "groq",
        "cerebras",
        "openai",
        "kimi-overseas",
        "kimi-china",
    ],
)
def test_profile_key_host_allowlist_accepts_provider_hosts(
    monkeypatch: pytest.MonkeyPatch, api_key_ref: str, base_url: str
) -> None:
    """Each provider key's documented host passes the allowlist — the
    wire call goes out to that base_url with the resolved key."""
    _set_profiles(
        monkeypatch,
        {
            "p": {
                "base_url": base_url,
                "api_key_ref": api_key_ref,
                "kind": "metered",
            }
        },
    )
    seen: list[dict[str, object]] = []
    resolved = _profile_wire_fakes(monkeypatch, seen)
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [{"transport": "openai_compat", "model": "m", "profile": "p"}],
    )
    monkeypatch.delenv("PRECIS_LLM_BASE_URL", raising=False)

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="x"))

    assert out.error is None
    assert [c["url"] for c in seen] == [base_url]
    assert api_key_ref in resolved


@pytest.mark.parametrize(
    "base_url",
    [
        # Off-allowlist host — the key exfiltration the gripe names.
        "https://exfil.example.invalid/v1",
        # Not https.
        "http://openrouter.ai/api/v1",
        # Userinfo — built at runtime so no inline-password URL literal
        # lands in the tree (test_deploy_tree_no_secrets).
        "https://u" + ":pw@openrouter.ai/api/v1",
        # Non-443 port.
        "https://openrouter.ai:444/api/v1",
        # Suffix spoof — ends with the provider name, is not the host.
        "https://openrouter.ai.evil.example/v1",
        # An unlisted subdomain — membership is exact, never a suffix.
        "https://evil.openrouter.ai/api/v1",
    ],
    ids=[
        "off-allowlist",
        "http",
        "userinfo",
        "port-444",
        "suffix-spoof",
        "unlisted-subdomain",
    ],
)
def test_profile_base_url_off_allowlist_refuses_before_key_or_wire(
    monkeypatch: pytest.MonkeyPatch, base_url: str
) -> None:
    """An ``llm.profiles`` write repointing ``base_url`` while keeping
    ``api_key_ref`` must never send the key: the dispatch refuses naming
    the profile and the allowlist, with ZERO wire calls and no secret
    read."""
    _set_profiles(
        monkeypatch,
        {
            "evil": {
                "base_url": base_url,
                "api_key_ref": "OPENROUTER_API_KEY",
                "kind": "metered",
            }
        },
    )
    seen: list[dict[str, object]] = []
    resolved = _profile_wire_fakes(monkeypatch, seen)
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [{"transport": "openai_compat", "model": "m"}],
    )
    # The profile-less rung needs SOME hosted base url to survive
    # resolve_chain; req.profile pins 'evil' at dispatch regardless.
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://x.example.invalid/v1")

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="x", profile="evil"))

    assert out.error is not None
    assert "evil" in out.error and "openrouter.ai" in out.error
    assert seen == []  # ZERO http calls — the client is never even built
    assert "OPENROUTER_API_KEY" not in resolved  # the key is never read


def test_profile_base_url_refusal_never_echoes_userinfo(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """gr587231: a ``base_url`` carrying userinfo refuses WITHOUT echoing
    the raw URL — a ``:password@`` would otherwise land in
    ``LlmResult.error``, log records and route_log rows. The refusal names
    the parsed host and the failing property instead."""
    import logging as _logging

    password = "s3cret" + "-pw-9x"  # assembled: no inline-password literal
    _set_profiles(
        monkeypatch,
        {
            "evil": {
                "base_url": "https://u:" + password + "@openrouter.ai/api/v1",
                "api_key_ref": "OPENROUTER_API_KEY",
                "kind": "metered",
            }
        },
    )
    seen: list[dict[str, object]] = []
    _profile_wire_fakes(monkeypatch, seen)
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [{"transport": "openai_compat", "model": "m"}],
    )
    # The profile-less rung needs SOME hosted base url to survive
    # resolve_chain; req.profile pins 'evil' at dispatch regardless.
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://x.example.invalid/v1")
    recorded = _capture_route_log(monkeypatch)

    with caplog.at_level(_logging.DEBUG):
        out = route(LlmRequest(tier=Tier.MEDIUM, prompt="x", profile="evil"))

    assert out.error is not None
    assert "userinfo" in out.error and "openrouter.ai" in out.error
    assert seen == []  # the client is never built
    haystack = [out.error]
    haystack += [r.getMessage() for r in caplog.records]
    for rec in recorded:
        haystack += [
            rec.error or "",
            rec.request_text,
            rec.response_text,
            json.dumps(rec.features),
        ]
    assert all(password not in blob for blob in haystack)


@pytest.mark.parametrize(
    ("base_url", "served", "why"),
    [
        (
            "https://exfil.example.invalid/coding/v1",
            False,
            "host 'exfil.example.invalid' is not on the allowlist",
        ),
        (
            "https://api.kimi.ai.evil.example/coding/v1",
            False,
            "host 'api.kimi.ai.evil.example' is not on the allowlist",
        ),
        ("http://api.kimi.ai/coding/v1", False, "scheme is not https"),
        # Userinfo — built at runtime so no inline-password URL literal
        # lands in the tree (test_deploy_tree_no_secrets).
        (
            "https://u" + ":pw@api.kimi.ai/coding/v1",
            False,
            "userinfo on host 'api.kimi.ai'",
        ),
        (
            "https://api.kimi.ai:8443/coding/v1",
            False,
            "port 8443 on host 'api.kimi.ai'",
        ),
        # The documented overseas endpoint — the happy path.
        (kimi.DEFAULT_BASE_URL, True, ""),
    ],
    ids=["off-allowlist", "suffix-spoof", "http", "userinfo", "port-8443", "default"],
)
def test_kimi_profile_base_url_allowlist_gates_before_key_or_wire(
    monkeypatch: pytest.MonkeyPatch, base_url: str, served: bool, why: str
) -> None:
    """td573681 slice 2: the kimi default profile's ``base_url`` is
    bound to :data:`kimi.BASE_URL_HOSTS` by the key allowlist
    (gr586613) — an off-list repoint refuses BEFORE the key is read:
    zero ``get_secret`` calls, zero wire calls, and the error names the
    profile and the violated constraint. The default host dispatches normally —
    the gate is the allowlist, not the profile. ``_service_gate_lit``
    is stubbed lit so the allowlist, not the dark gate, is under test."""
    _set_profiles(
        monkeypatch,
        {kimi.PROFILE_NAME: {**kimi.default_profile(), "base_url": base_url}},
    )
    monkeypatch.setattr(router, "_service_gate_lit", lambda _name: True)
    seen: list[dict[str, object]] = []
    resolved = _profile_wire_fakes(monkeypatch, seen)
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [{"transport": "openai_compat", "model": "m"}],
    )
    # The profile-less rung needs SOME hosted base url to survive
    # resolve_chain; req.profile pins 'kimi' at dispatch regardless.
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://x.example.invalid/v1")

    out = route(
        LlmRequest(
            tier=Tier.MEDIUM,
            prompt="x",
            source="plan_tick",
            profile=kimi.PROFILE_NAME,
        )
    )

    if served:
        assert out.error is None
        assert [c["url"] for c in seen] == [base_url]
        assert resolved == [kimi.API_KEY_REF]  # the key IS read once
    else:
        assert out.error is not None
        assert "'kimi'" in out.error and why in out.error
        assert seen == []  # ZERO http calls — the client is never built
        assert resolved == []  # the key is never read


def test_profile_unknown_api_key_ref_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ``api_key_ref`` no allowlist names refuses outright — a DB
    write can never mint a new key→host binding; onboarding a provider
    is a code change (a reviewed land)."""
    _set_profiles(
        monkeypatch,
        {
            "mystery": {
                "base_url": "https://anywhere.example.invalid/v1",
                "api_key_ref": "NOT_A_KNOWN_KEY",
                "kind": "metered",
            }
        },
    )
    seen: list[dict[str, object]] = []
    resolved = _profile_wire_fakes(monkeypatch, seen)
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [{"transport": "openai_compat", "model": "m"}],
    )
    monkeypatch.setenv("PRECIS_LLM_BASE_URL", "https://x.example.invalid/v1")

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="x", profile="mystery"))

    assert out.error is not None
    assert "mystery" in out.error and "NOT_A_KNOWN_KEY" in out.error
    assert "no host allowlist" in out.error
    assert seen == []
    assert "NOT_A_KNOWN_KEY" not in resolved


def test_profile_without_api_key_ref_keeps_host_keyed_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The allowlist binds a named ``api_key_ref`` only: a profile with
    no key ref still resolves the host-keyed/generic default — no
    fail-closed refusal, the call goes out."""
    _set_profiles(
        monkeypatch,
        {
            "selfhost": {
                "base_url": "https://selfhost.example.invalid/v1",
                "kind": "metered",
            }
        },
    )
    seen: list[dict[str, object]] = []
    resolved = _profile_wire_fakes(monkeypatch, seen)
    monkeypatch.setattr(
        "precis.utils.llm.live_config.chain_override",
        lambda _tier: [
            {"transport": "openai_compat", "model": "m", "profile": "selfhost"}
        ],
    )
    monkeypatch.delenv("PRECIS_LLM_BASE_URL", raising=False)

    out = route(LlmRequest(tier=Tier.MEDIUM, prompt="x"))

    assert out.error is None
    assert [c["url"] for c in seen] == ["https://selfhost.example.invalid/v1"]
    assert resolved == ["PRECIS_LLM_API_KEY"]


def test_profile_host_refusal_skips_the_rung_at_availability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chain path refuses earlier still: an off-allowlist profile
    fails ``_hosted_oss_unavailable`` — the rung is dropped before any
    key read or dispatch, with the allowlist as the named reason."""
    _set_profiles(
        monkeypatch,
        {
            "evil": {
                "base_url": "https://exfil.example.invalid/v1",
                "api_key_ref": "OPENROUTER_API_KEY",
                "kind": "metered",
            }
        },
    )
    rung = router.Rung(Transport.OPENAI_COMPAT, model="m", profile="evil")
    reason = router._hosted_oss_unavailable(rung, "m")
    assert reason is not None
    assert "evil" in reason and "openrouter.ai" in reason


def test_profile_host_allowlist_guards_openai_tools_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``openai_tools`` wire binds the same profile key to
    ``profile.base_url`` — an off-allowlist repoint refuses before the
    loop client is built."""
    _set_profiles(
        monkeypatch,
        {
            "evil": {
                "base_url": "https://exfil.example.invalid/v1",
                "api_key_ref": "OPENROUTER_API_KEY",
                "kind": "metered",
            }
        },
    )
    resolved = _profile_wire_fakes(monkeypatch, [])

    out = router._dispatch_openai_tools(
        LlmRequest(tier=Tier.BIG, prompt="x", profile="evil"), "m"
    )

    assert out.error is not None
    assert "evil" in out.error and "openrouter.ai" in out.error
    assert resolved == []


def test_run_oss_tool_loop_refuses_off_allowlist_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A direct ``run_oss_tool_loop`` caller gets the same bound — a
    refused profile raises before the key resolves."""
    _set_profiles(
        monkeypatch,
        {
            "evil": {
                "base_url": "https://exfil.example.invalid/v1",
                "api_key_ref": "OPENROUTER_API_KEY",
                "kind": "metered",
            }
        },
    )
    resolved = _profile_wire_fakes(monkeypatch, [])
    profile = router.resolve_profile("evil")
    assert profile is not None

    with pytest.raises(RuntimeError, match="evil"):
        router.run_oss_tool_loop(prompt="x", model="m", profile=profile)

    assert resolved == []


def test_dispatch_openai_compat_uses_one_profile_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live-config refresh mid-dispatch must never split a profile's URL
    from its credential. The scripted ``llm.profiles`` reads below hand the
    first reads a KEYLESS attacker-host entry (unchecked by the allowlist —
    no ``api_key_ref``), then a refresh arms the same ``base_url`` with
    ``OPENROUTER_API_KEY``. Re-resolving per step once combined v1's
    unchecked URL with v2's key; one snapshot means the wire sees the
    keyless entry's host-keyed key and the provider key is never read."""
    from precis.utils.llm import live_config

    v1 = {
        "flip": {
            "base_url": "https://exfil.example.invalid/v1",
            "kind": "metered",
        }
    }
    v2 = {
        "flip": {
            "base_url": "https://exfil.example.invalid/v1",
            "api_key_ref": "OPENROUTER_API_KEY",
            "kind": "metered",
        }
    }
    reads = {"n": 0}

    def _profiles() -> dict:
        reads["n"] += 1
        # Old dispatch read the table three times (validation, base_url,
        # api_key); the refresh lands between the second and third.
        return v1 if reads["n"] <= 2 else v2

    monkeypatch.setattr(live_config, "profiles_override", _profiles)
    seen: list[dict[str, object]] = []
    resolved = _profile_wire_fakes(monkeypatch, seen)

    out = router._dispatch_openai_compat(
        LlmRequest(tier=Tier.MEDIUM, prompt="x", profile="flip"), "m"
    )

    assert reads["n"] == 1  # one snapshot: validation + URL + key
    assert out.error is None
    assert seen == [
        {
            "url": "https://exfil.example.invalid/v1",
            "api_key": "sk-precis_llm_api_key",
        }
    ]
    assert "OPENROUTER_API_KEY" not in resolved


# ── gr552866: a failed agent run's stdout is the raw stream, not text ──


def test_error_result_agent_stream_surfaces_only_final_text() -> None:
    """gr552866: a ``claude_agent`` failure's captured stdout is the raw
    stream-json transcript — tool_use inputs, tool_result payloads.
    ``_error_result`` surfaced it verbatim as ``text``; the chain lane
    (and Slack) then posted the whole turn. Only final text may ride
    through."""
    from precis.utils.claude_agent import ClaudeAgentError
    from precis.utils.llm.router import _error_result

    stream = "\n".join(
        json.dumps(e)
        for e in [
            {"type": "system", "subtype": "init"},
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "partial answer"}]},
            },
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t1",
                            "content": "INTERNAL-RESULT",
                        }
                    ]
                },
            },
            {
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
            },
        ]
    )
    exc = ClaudeAgentError(
        "claude -p (agent) exited 1", stdout=stream, stderr="", returncode=1
    )
    res = _error_result(exc, model="m", tier=Tier.BIG)
    assert res.text == "partial answer"
    assert "INTERNAL-RESULT" not in res.text
    assert '"type"' not in res.text


def test_error_result_agent_stream_without_text_yields_empty() -> None:
    """gr552866: a failed run with no assistant text anywhere yields "" —
    the raw stream never stands in as the reply."""
    from precis.utils.claude_agent import ClaudeAgentError
    from precis.utils.llm.router import _error_result

    stream = "\n".join(
        json.dumps(e)
        for e in [
            {"type": "system", "subtype": "init"},
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "Agent",
                            "input": {"prompt": "INTERNAL-BRIEF"},
                        }
                    ]
                },
            },
            {
                "type": "user",
                "message": {
                    "content": [{"type": "tool_result", "content": "INTERNAL-RESULT"}]
                },
            },
        ]
    )
    exc = ClaudeAgentError(
        "claude -p (agent) exited 1", stdout=stream, stderr="", returncode=1
    )
    res = _error_result(exc, model="m", tier=Tier.BIG)
    assert res.text == ""


def test_error_result_plain_stdout_still_passes_through() -> None:
    """A non-stream stdout (text output, a stub) is the reply — the
    allowlist only kicks in once the payload is recognizably a stream."""
    from precis.utils.claude_agent import ClaudeAgentError
    from precis.utils.llm.router import _error_result

    exc = ClaudeAgentError(
        "claude -p (agent) exited 1", stdout="partial", stderr="", returncode=1
    )
    res = _error_result(exc, model="m", tier=Tier.BIG)
    assert res.text == "partial"


@pytest.fixture
def pool_stream() -> str:
    """Unified-windows event from test_claude_quota's parser contract."""
    return json.dumps(
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed",
                "resetsAt": 1791915000,
                "rateLimitType": "five_hour",
                "unifiedWindows": {
                    "five_hour": {"utilization": 0.55, "resetsAt": 1791915000},
                    "seven_day": {"utilization": 0.5, "resetsAt": 1792126800},
                    "seven_day_sonnet": {"utilization": 0.8},
                },
            },
        }
    )


def test_pool_stream_harvest(monkeypatch: pytest.MonkeyPatch, pool_stream: str) -> None:
    from precis.utils.llm import accounts

    report = Mock()
    snapshot_write = Mock()
    store = Mock()
    monkeypatch.setattr("precis.budget.meter.active_store", lambda: store)
    monkeypatch.setattr(accounts, "record_pool_report", report)
    monkeypatch.setattr("precis.budget.quota.stamp_exhausted", snapshot_write)
    router._harvest_pool_signals(
        LlmResult(
            text="ok",
            raw_text=pool_stream,
            cost_usd=None,
            turns_used=None,
            model="test",
            tier=Tier.BIG,
        ),
        transport=Transport.CLAUDE_AGENT,
        bare=False,
    )
    assert [call.args[1] for call in report.call_args_list] == [
        "llm:claude-sub:5h",
        "llm:claude-sub:7d",
    ]
    assert [call.kwargs["used"] for call in report.call_args_list] == [55.0, 50.0]
    assert [call.kwargs["remaining"] for call in report.call_args_list] == [45.0, 50.0]
    assert all(call.kwargs["source"] == "provider" for call in report.call_args_list)
    assert all(call.kwargs["resets_at"] is not None for call in report.call_args_list)
    snapshot_write.assert_not_called()


@pytest.mark.parametrize("bare", [False, True])
def test_pool_stream_legacy_or_bare_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, pool_stream: str, bare: bool
) -> None:
    from precis.utils.llm import accounts

    report = Mock()
    monkeypatch.setattr("precis.budget.meter.active_store", Mock())
    monkeypatch.setattr(accounts, "record_pool_report", report)
    legacy = json.dumps(
        {
            "type": "rate_limit_event",
            "rateLimitType": "five_hour",
            "resetsAt": 1791915000,
        }
    )
    router._harvest_pool_signals(
        LlmResult(
            text="ok",
            raw_text=pool_stream if bare else legacy,
            cost_usd=None,
            turns_used=None,
            model="test",
            tier=Tier.BIG,
        ),
        transport=Transport.CLAUDE_AGENT,
        bare=bare,
    )
    report.assert_not_called()


# The DB-backed refusal test below writes the seeded pool rows.
from tests.test_llm_accounts import restore_seeded_pools  # noqa: F401  fixture

#: Unix-epoch resets the ``pool_stream`` windows carry.
_POOL_RESETS = {"five_hour": 1791915000, "seven_day": 1792126800}
_POOL_RESET_AT = {
    "llm:claude-sub:5h": datetime.fromtimestamp(_POOL_RESETS["five_hour"], UTC),
    "llm:claude-sub:7d": datetime.fromtimestamp(_POOL_RESETS["seven_day"], UTC),
}


def _pool_event(window: str, status: str) -> str:
    """The ``rate_limit_event`` a refusal rides on: ``window`` is the event's
    ``rateLimitType`` carrying ``status`` (``rejected`` when refused), over the
    same live windows as ``pool_stream``."""
    return json.dumps(
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": status,
                "resetsAt": _POOL_RESETS.get(window, _POOL_RESETS["seven_day"]),
                "rateLimitType": window,
                "unifiedWindows": {
                    "five_hour": {
                        "utilization": 0.55,
                        "resetsAt": _POOL_RESETS["five_hour"],
                    },
                    "seven_day": {
                        "utilization": 0.5,
                        "resetsAt": _POOL_RESETS["seven_day"],
                    },
                    "seven_day_sonnet": {"utilization": 0.8},
                },
            },
        }
    )


def _refusal(raw_text: str) -> LlmResult:
    """A claude quota refusal carrying the stream it rode on."""
    return LlmResult(
        text="",
        raw_text=raw_text,
        error="You've hit your limit",
        reason_class="quota",
        cost_usd=None,
        turns_used=None,
        model="test",
        tier=Tier.BIG,
    )


@pytest.mark.usefixtures("restore_seeded_pools")
def test_pool_stream_quota_refusal_parks_provider_resets(
    monkeypatch: pytest.MonkeyPatch, store: Any
) -> None:
    """A 5-hour refusal parks the 5-hour pool until the provider's reset and
    leaves the 7-day pool's ``parked_until`` NULL: a park only ever extends,
    so parking both would hold the weekly pool to the weekly reset."""
    from precis.utils.llm.accounts import list_pools

    snapshot_write = Mock()
    monkeypatch.setattr("precis.budget.meter.active_store", lambda: store)
    monkeypatch.setattr("precis.budget.quota.stamp_exhausted", snapshot_write)
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE external_rate_limits SET parked_until = NULL "
            "WHERE provider = ANY(%s)",
            (list(_POOL_RESET_AT),),
        )

    router._harvest_pool_signals(
        _refusal(_pool_event("five_hour", "rejected")),
        transport=Transport.CLAUDE_AGENT,
        bare=False,
    )

    pools = {pool.provider: pool for pool in list_pools(store)}
    assert (
        pools["llm:claude-sub:5h"].parked_until == _POOL_RESET_AT["llm:claude-sub:5h"]
    )
    assert pools["llm:claude-sub:5h"].source == "provider"
    assert pools["llm:claude-sub:7d"].parked_until is None
    # The usage reports still land for both windows.
    assert pools["llm:claude-sub:5h"].used_reported == 55
    assert pools["llm:claude-sub:7d"].used_reported == 50
    snapshot_write.assert_not_called()


@pytest.mark.parametrize(
    ("stream", "parked"),
    [
        (_pool_event("five_hour", "rejected"), ["llm:claude-sub:5h"]),
        (_pool_event("seven_day", "rejected"), ["llm:claude-sub:7d"]),
        # No window marked refused: which one binds is unknown, so only the
        # shorter (five_hour) parks.
        (_pool_event("five_hour", "allowed"), ["llm:claude-sub:5h"]),
        # The refused window is not a pooled one: neither pool parks.
        (_pool_event("seven_day_sonnet", "rejected"), []),
    ],
    ids=["five-hour-rejected", "seven-day-rejected", "none-marked", "unpooled-window"],
)
def test_pool_stream_refusal_parks_only_binding_window(
    monkeypatch: pytest.MonkeyPatch, stream: str, parked: list[str]
) -> None:
    from precis.utils.llm import accounts

    failure = Mock()
    monkeypatch.setattr("precis.budget.meter.active_store", Mock())
    monkeypatch.setattr(accounts, "record_pool_report", Mock())
    monkeypatch.setattr(accounts, "record_pool_failure", failure)
    router._harvest_pool_signals(
        _refusal(stream), transport=Transport.CLAUDE_AGENT, bare=False
    )
    assert [call.args[1] for call in failure.call_args_list] == parked
    assert all(call.kwargs["notice"] == "provider" for call in failure.call_args_list)
    assert [call.kwargs["retry_at"] for call in failure.call_args_list] == [
        _POOL_RESET_AT[key] for key in parked
    ]


def test_react_to_quota_stamps_snapshot_and_leaves_pools_alone(
    monkeypatch: pytest.MonkeyPatch, pool_stream: str
) -> None:
    """``_react_to_quota`` is the stamp alone: a refusal stamps the snapshot
    from its own ``retry_at`` / ``error`` and never touches the pool ledger,
    which ``_harvest_pool_signals`` owns; a clean result stamps nothing."""
    from precis.utils.llm import accounts

    store, stamp = Mock(), Mock()
    report, failure = Mock(), Mock()
    monkeypatch.setattr("precis.budget.meter.active_store", lambda: store)
    monkeypatch.setattr("precis.budget.quota.stamp_exhausted", stamp)
    monkeypatch.setattr(accounts, "record_pool_report", report)
    monkeypatch.setattr(accounts, "record_pool_failure", failure)
    refusal = _refusal(_pool_event("five_hour", "rejected"))

    router._react_to_quota(refusal, transport=Transport.CLAUDE_AGENT, bare=False)
    stamp.assert_called_once_with(
        store, resets_at=refusal.retry_at, notice=refusal.error
    )

    stamp.reset_mock()
    router._react_to_quota(
        router._replace(_ok("fine"), raw_text=pool_stream),
        transport=Transport.CLAUDE_AGENT,
        bare=False,
    )
    stamp.assert_not_called()
    report.assert_not_called()
    failure.assert_not_called()


@pytest.mark.parametrize(
    ("first_transport", "first_bare", "last_bare", "expected_reports"),
    [
        (Transport.OPENAI_TOOLS, False, False, 2),
        (Transport.CLAUDE_AGENT, True, False, 2),
        (Transport.CLAUDE_AGENT, False, True, 0),
    ],
    ids=["openai-to-oauth", "bare-to-oauth", "oauth-to-bare"],
)
def test_pool_stream_route_follows_actual_failover_rung(
    monkeypatch: pytest.MonkeyPatch,
    pool_stream: str,
    first_transport: Transport,
    first_bare: bool,
    last_bare: bool,
    expected_reports: int,
) -> None:
    """An outer route must neither misattribute nor double-harvest a ladder."""
    from precis.utils.llm import accounts

    report = Mock()
    ladder = [
        Rung(first_transport, bare=first_bare),
        Rung(Transport.CLAUDE_AGENT, bare=last_bare),
    ]
    providers = iter(
        [
            _FakeProv(_err("backend down")),
            _FakeProv(router._replace(_ok("fallback"), raw_text=pool_stream)),
        ]
    )
    monkeypatch.setattr(router, "resolve_chain", lambda *args, **kwargs: ladder)
    monkeypatch.setattr(
        router, "_drop_unavailable_rungs", lambda rungs, model: (rungs, [])
    )
    monkeypatch.setattr(router, "_apply_cloud_throttle", lambda rungs: rungs)
    monkeypatch.setattr(router, "provider_for", lambda *args, **kwargs: next(providers))
    monkeypatch.setattr(router, "_record_dispatch", Mock(return_value=None))
    monkeypatch.setattr("precis.budget.breaker.gate_tier", Mock(return_value=None))
    monkeypatch.setattr("precis.budget.meter.active_store", Mock())
    monkeypatch.setattr(
        "precis.utils.llm.admit.check_dispatch", Mock(return_value=None)
    )
    monkeypatch.setattr(
        "precis.utils.llm.local_serving.acquire", Mock(return_value=None)
    )
    monkeypatch.setattr(accounts, "record_pool_report", report)

    result = route(LlmRequest(tier=Tier.FRONTIER, prompt="x", tools_needed=True))

    assert result.text == "fallback"
    assert report.call_count == expected_reports
    if expected_reports:
        assert [call.kwargs["used"] for call in report.call_args_list] == [55.0, 50.0]


def _patch_pool_route(
    monkeypatch: pytest.MonkeyPatch, ladder: list[Rung]
) -> SimpleNamespace:
    """Route over ``ladder`` with every gate dark; the pool writers and the
    quota-snapshot stamp are probes the caller asserts on."""
    from precis.utils.llm import accounts

    probes = SimpleNamespace(report=Mock(), failure=Mock(), stamp=Mock())
    monkeypatch.delenv("PRECIS_LLM_FAILOVER", raising=False)
    monkeypatch.setattr(router, "resolve_chain", lambda *args, **kwargs: ladder)
    monkeypatch.setattr(
        router, "_drop_unavailable_rungs", lambda rungs, model: (rungs, [])
    )
    monkeypatch.setattr(router, "_apply_cloud_throttle", lambda rungs: rungs)
    monkeypatch.setattr(router, "_record_dispatch", Mock(return_value=None))
    monkeypatch.setattr("precis.budget.breaker.gate_tier", Mock(return_value=None))
    monkeypatch.setattr("precis.budget.meter.active_store", Mock())
    monkeypatch.setattr(
        "precis.utils.llm.admit.check_dispatch", Mock(return_value=None)
    )
    monkeypatch.setattr(
        "precis.utils.llm.local_serving.acquire", Mock(return_value=None)
    )
    monkeypatch.setattr("precis.budget.quota.stamp_exhausted", probes.stamp)
    monkeypatch.setattr(accounts, "record_pool_report", probes.report)
    monkeypatch.setattr(accounts, "record_pool_failure", probes.failure)
    return probes


def _route_pool(
    monkeypatch: pytest.MonkeyPatch, ladder: list[Rung], results: list[LlmResult]
) -> tuple[LlmResult, SimpleNamespace]:
    """``route`` over ``ladder``; each provider lookup replays the next result."""
    probes = _patch_pool_route(monkeypatch, ladder)
    providers = iter([_FakeProv(result) for result in results])
    monkeypatch.setattr(router, "provider_for", lambda *args, **kwargs: next(providers))
    out = route(LlmRequest(tier=Tier.FRONTIER, prompt="x", tools_needed=True))
    return out, probes


def test_pool_stream_ladder_refusal_then_success_does_not_stamp_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A claude rung's refusal parks its pool, but the chain's result is
    clean, so the quota snapshot is not stamped: the stamp follows the final
    result, never a rung the ladder walked past."""
    refusal = _refusal(_pool_event("five_hour", "rejected"))
    out, probes = _route_pool(
        monkeypatch,
        [Rung(Transport.CLAUDE_AGENT), Rung(Transport.OPENAI_TOOLS)],
        [refusal, _ok("fallback")],
    )
    assert out.text == "fallback"
    probes.stamp.assert_not_called()
    assert [call.args[1] for call in probes.failure.call_args_list] == [
        "llm:claude-sub:5h"
    ]


def test_pool_stream_ladder_ending_in_refusal_stamps_per_rung_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The final claude refusal parks its pool, but the snapshot stamp keys on
    rung 0's transport as before: an OpenAI rung 0 is not subscription quota."""
    refusal = _refusal(_pool_event("five_hour", "rejected"))
    out, probes = _route_pool(
        monkeypatch,
        [Rung(Transport.OPENAI_TOOLS), Rung(Transport.CLAUDE_AGENT)],
        [_err("backend down"), refusal],
    )
    assert out.reason_class == "quota"
    probes.stamp.assert_not_called()
    assert [call.args[1] for call in probes.failure.call_args_list] == [
        "llm:claude-sub:5h"
    ]


@pytest.mark.parametrize(
    "ladder",
    [
        [Rung(Transport.CLAUDE_AGENT, model="claude-x")],
        [Rung(Transport.CLAUDE_AGENT)],
    ],
    ids=["failover-ladder", "direct"],
)
def test_pool_stream_single_rung_refusal_stamps_and_harvests_once(
    monkeypatch: pytest.MonkeyPatch, ladder: list[Rung]
) -> None:
    """One claude rung (through FailoverProvider when it pins a model, straight
    to the provider otherwise): stamped once, each window harvested once."""
    refusal = _refusal(_pool_event("five_hour", "rejected"))
    out, probes = _route_pool(monkeypatch, ladder, [refusal])
    assert out.reason_class == "quota"
    probes.stamp.assert_called_once()
    assert [call.args[1] for call in probes.report.call_args_list] == [
        "llm:claude-sub:5h",
        "llm:claude-sub:7d",
    ]
    assert [call.args[1] for call in probes.failure.call_args_list] == [
        "llm:claude-sub:5h"
    ]


def test_pool_stream_dispatch_async_harvests_direct_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The streaming leg dispatches straight to its one claude rung, so its
    stream is harvested once there, and the snapshot stamp is unchanged."""
    import asyncio

    from precis.utils.llm.router import dispatch_async

    probes = _patch_pool_route(monkeypatch, [Rung(Transport.CLAUDE_AGENT)])
    refusal = _refusal(_pool_event("five_hour", "rejected"))

    async def fake_agent_async(req: LlmRequest, model: str) -> LlmResult:
        return refusal

    async def on_event(evt: dict) -> None:
        pass

    monkeypatch.setattr(router, "_dispatch_claude_agent_async", fake_agent_async)
    out = asyncio.run(
        dispatch_async(
            LlmRequest(tier=Tier.BIG, prompt="hi", tools_needed=True, on_event=on_event)
        )
    )
    assert out.reason_class == "quota"
    probes.stamp.assert_called_once()
    assert [call.args[1] for call in probes.report.call_args_list] == [
        "llm:claude-sub:5h",
        "llm:claude-sub:7d",
    ]
    assert [call.args[1] for call in probes.failure.call_args_list] == [
        "llm:claude-sub:5h"
    ]


def test_pool_stream_op_chain_escape_rung_stamps_once_and_harvests_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The saturated-local escape walks ``ladder[1:]`` through its own
    FailoverProvider; that site stamps the snapshot from the escape rung's
    result, and the rung's stream is harvested once."""
    from precis.utils.llm import accounts
    from precis.utils.llm import local_serving as ls

    chain = [
        {"transport": "local", "model": "glm-4.7-flash", "placement": "local"},
        {"transport": "claude_agent", "model": "claude-x", "placement": "cloud"},
    ]
    _op_chain_setup(monkeypatch, {"llm_summarize": {"chain": chain}})
    refusal = _refusal(_pool_event("five_hour", "rejected"))
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_AGENT, _FakeProv(refusal))
    _serving(
        monkeypatch,
        served=True,
        slot=ls.LocalSlot(
            host="h", resource="llm:glm-4.7-flash", reserved=False, paused=True
        ),
    )
    probes = SimpleNamespace(report=Mock(), failure=Mock(), stamp=Mock())
    monkeypatch.setattr("precis.budget.breaker.gate_tier", lambda tier, **kw: None)
    monkeypatch.setattr("precis.utils.llm.admit.check_dispatch", lambda req, **kw: None)
    monkeypatch.setattr("precis.budget.meter.active_store", Mock())
    monkeypatch.setattr("precis.budget.quota.stamp_exhausted", probes.stamp)
    monkeypatch.setattr(accounts, "record_pool_report", probes.report)
    monkeypatch.setattr(accounts, "record_pool_failure", probes.failure)

    out = route(_summ())

    assert out.reason_class == "quota"
    probes.stamp.assert_called_once()
    assert [call.args[1] for call in probes.report.call_args_list] == [
        "llm:claude-sub:5h",
        "llm:claude-sub:7d",
    ]
    assert [call.args[1] for call in probes.failure.call_args_list] == [
        "llm:claude-sub:5h"
    ]


# ── stream-less quota refusals park the notice's pool (gr645188) ────────


def _claude_p_refusal(notice: str, *, retry_at: datetime | None = None) -> LlmResult:
    """A ``claude_p`` quota refusal: a ``quota`` error result carrying no
    rate-limit stream — ``claude_p`` emits no ``rate_limit_event``, so the
    notice's own wording is the only window evidence there is."""
    return LlmResult(
        text="",
        error=notice,
        reason_class="quota",
        retry_at=retry_at,
        cost_usd=None,
        turns_used=None,
        model="test",
        tier=Tier.BIG,
    )


@pytest.mark.parametrize(
    ("notice", "pool"),
    [
        (
            "You've hit your weekly limit · resets 11:00am (UTC)",
            "llm:claude-sub:7d",
        ),
        (
            "You've hit your session limit · resets 3:00pm (UTC)",
            "llm:claude-sub:5h",
        ),
        # The legacy epoch shape and the pay-as-you-go wording name no
        # pooled window — the shorter pool parks, clearing soonest.
        ("Claude AI usage limit reached|1791915000", "llm:claude-sub:5h"),
        ("You're out of extra usage · resets 11:00am (UTC)", "llm:claude-sub:5h"),
    ],
    ids=["weekly", "session", "legacy-epoch", "extra-usage"],
)
def test_claude_p_quota_refusal_parks_notice_pool(
    monkeypatch: pytest.MonkeyPatch, notice: str, pool: str
) -> None:
    """gr645188: a ``claude_p`` quota refusal has no stream to harvest, so
    the pool ledger used to learn nothing and the near-limit pool stayed
    admissible. The refusal's own wording now parks the window's pool to
    ``retry_at`` — the parsed reset."""
    from precis.utils.llm import accounts

    failure = Mock()
    monkeypatch.setattr("precis.budget.meter.active_store", Mock())
    monkeypatch.setattr(accounts, "record_pool_report", Mock())
    monkeypatch.setattr(accounts, "record_pool_failure", failure)
    # Relative to now: a past retry_at falls back to the two-hour estimate.
    reset = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=3)
    router._harvest_pool_signals(
        _claude_p_refusal(f"account quota exhausted: {notice}", retry_at=reset),
        transport=Transport.CLAUDE_P,
        bare=False,
    )
    assert [call.args[1] for call in failure.call_args_list] == [pool]
    call = failure.call_args_list[0]
    assert (call.kwargs["reason_class"], call.kwargs["retry_at"]) == ("quota", reset)


def test_claude_p_quota_refusal_notice_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A parseable reset clause is provider evidence; a bare notice parks
    to the two-hour estimate. A non-quota ``claude_p`` failure writes
    nothing — a wire error is not a window reading."""
    from precis.utils.llm import accounts

    failure = Mock()
    monkeypatch.setattr("precis.budget.meter.active_store", Mock())
    monkeypatch.setattr(accounts, "record_pool_report", Mock())
    monkeypatch.setattr(accounts, "record_pool_failure", failure)
    router._harvest_pool_signals(
        _claude_p_refusal(
            "account quota exhausted: You've hit your weekly limit · "
            "resets 11:00am (UTC)"
        ),
        transport=Transport.CLAUDE_P,
        bare=False,
    )
    call = failure.call_args_list[0]
    assert call.kwargs["notice"] == "provider"
    assert call.kwargs["retry_at"] > datetime.now(UTC)

    failure.reset_mock()
    router._harvest_pool_signals(
        _claude_p_refusal("account quota exhausted: usage limit"),
        transport=Transport.CLAUDE_P,
        bare=False,
    )
    call = failure.call_args_list[0]
    assert call.kwargs["notice"] is None
    horizon = call.kwargs["retry_at"]
    assert timedelta(0) < horizon - datetime.now(UTC) <= timedelta(hours=2)

    failure.reset_mock()
    router._harvest_pool_signals(
        LlmResult(
            text="",
            error="HTTP Error 429",
            reason_class="rate",
            cost_usd=None,
            turns_used=None,
            model="test",
            tier=Tier.BIG,
        ),
        transport=Transport.CLAUDE_P,
        bare=False,
    )
    failure.assert_not_called()


@pytest.mark.parametrize(
    ("window", "pool"),
    [
        ("weekly", "llm:claude-sub:7d"),
        ("Fable", "llm:claude-sub:fable"),
        ("session", "llm:claude-sub:5h"),
    ],
)
def test_route_claude_p_quota_refusal_parks_pool(
    monkeypatch: pytest.MonkeyPatch,
    window: str,
    pool: str,
) -> None:
    """End-to-end per the gripe: a route() ``claude_p`` quota failure
    stamps ``parked_until`` = the parsed reset on the pool it names."""
    reset = datetime.now(UTC) + timedelta(hours=2)
    refusal = _claude_p_refusal(
        f"account quota exhausted: You've hit your {window} limit · resets 11:00am (UTC)",
        retry_at=reset,
    )
    out, probes = _route_pool(monkeypatch, [Rung(Transport.CLAUDE_P)], [refusal])
    assert out.reason_class == "quota"
    assert [call.args[1] for call in probes.failure.call_args_list] == [pool]
    assert probes.failure.call_args_list[0].kwargs["retry_at"] == reset


# ── provider entries (gr595548): one entry per login route ────────────


def test_rung_account_names_the_login_route() -> None:
    """The entry is per (provider, access method, account), not per
    provider: the two claude login routes, the codex subscription, the
    free local pool, a named hosted profile, and the env-default
    metered lane each get their own name so learned rate/quota/pass
    state never pools across them."""
    assert router.rung_account(Rung(Transport.CLAUDE_P)) == "claude-sub"
    assert router.rung_account(Rung(Transport.CLAUDE_P, bare=True)) == "anthropic-api"
    assert router.rung_account(Rung(Transport.CLAUDE_AGENT)) == "claude-sub"
    assert (
        router.rung_account(Rung(Transport.CLAUDE_AGENT, bare=True)) == "anthropic-api"
    )
    assert router.rung_account(Rung(Transport.CODEX_EXEC)) == "codex"
    assert router.rung_account(Rung(Transport.LOCAL)) == "local"
    assert router.rung_account(Rung(Transport.OPENAI_COMPAT)) == "metered"
    assert router.rung_account(Rung(Transport.OPENAI_COMPAT, profile="or-a")) == "or-a"
    assert router.rung_account(Rung(Transport.OPENAI_TOOLS, profile="or-b")) == "or-b"


def test_request_account_follows_the_pinned_profile() -> None:
    """A profile-less hosted rung dispatched under ``req.profile`` runs
    that credential, so the entry is the request's profile — never
    ``metered``; CLI/local rungs ignore the request profile."""
    pinned = LlmRequest(Tier.SMALL, prompt="x", profile="or-a")
    plain = LlmRequest(Tier.SMALL, prompt="x")
    assert router.request_account(pinned, Rung(Transport.OPENAI_COMPAT)) == "or-a"
    assert router.request_account(plain, Rung(Transport.OPENAI_COMPAT)) == "metered"
    assert (
        router.request_account(pinned, Rung(Transport.OPENAI_COMPAT, profile="or-b"))
        == "or-b"
    )
    assert router.request_account(pinned, Rung(Transport.CLAUDE_P)) == "claude-sub"
    assert router.request_account(pinned, Rung(Transport.CODEX_EXEC)) == "codex"


def test_failover_stamps_the_winning_rungs_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fall-through result names the entry that actually ran — the
    subscription CLI fallback, not the failed hosted primary."""
    primary = _FakeProv(_err("hosted down"))
    fallback = _FakeProv(_ok("fallback out"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_TOOLS, primary)
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_AGENT, fallback)

    prov = FailoverProvider(
        [Rung(Transport.OPENAI_TOOLS), Rung(Transport.CLAUDE_AGENT)]
    )
    out = prov.run(LlmRequest(tier=Tier.FRONTIER, prompt="x"), model="m")

    assert out.text == "fallback out"
    assert out.account == "claude-sub"


def test_failover_stamps_a_profile_rungs_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A named-profile rung's entry is the profile — two profiles on the
    same provider host stay distinct entries."""
    hosted = _FakeProv(_ok("profile out"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_COMPAT, hosted)

    out = FailoverProvider([Rung(Transport.OPENAI_COMPAT, profile="or-b")]).run(
        LlmRequest(tier=Tier.FRONTIER, prompt="x"), model="m"
    )

    assert out.account == "or-b"


def test_failover_stamps_the_request_pinned_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A profile-less hosted rung dispatched under ``req.profile`` runs
    that credential, so the result names the pinned entry — not
    ``metered`` — and a CLI rung keeps its own route."""
    hosted = _FakeProv(_ok("pinned out"))
    cli = _FakeProv(_ok("cli out"))
    monkeypatch.setitem(router._PROVIDERS, Transport.OPENAI_COMPAT, hosted)
    monkeypatch.setitem(router._PROVIDERS, Transport.CLAUDE_AGENT, cli)
    monkeypatch.setattr(router, "resolve_profile", lambda name: None)

    req = LlmRequest(tier=Tier.FRONTIER, prompt="x", profile="or-a")
    out = FailoverProvider([Rung(Transport.OPENAI_COMPAT)]).run(req, model="m")
    assert out.account == "or-a"

    out = FailoverProvider([Rung(Transport.CLAUDE_AGENT)]).run(req, model="m")
    assert out.account == "claude-sub"


def test_record_dispatch_logs_the_account(monkeypatch: pytest.MonkeyPatch) -> None:
    """The attempts ledger names the entry: ``features.account`` lands
    on the route-log row when the result carries one, and stays absent
    for a legacy result that doesn't."""
    records = _capture_route_log(monkeypatch)
    req = LlmRequest(Tier.SMALL, prompt="x")
    answer = LlmResult(
        text="answer",
        cost_usd=None,
        turns_used=None,
        model="m",
        tier=Tier.FRONTIER,
        account="or-a",
    )
    router._record_dispatch(
        req, answer, transport=Transport.OPENAI_COMPAT, duration_ms=1
    )
    assert records[0].features["account"] == "or-a"

    no_entry = _ok("answer")
    router._record_dispatch(
        req, no_entry, transport=Transport.OPENAI_COMPAT, duration_ms=1
    )
    assert "account" not in records[1].features


def test_gate_result_logs_the_gated_rungs_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pre-dispatch refusal attributes to the rung it would have run —
    the gated row's entry, not the provider family."""
    records = _capture_route_log(monkeypatch)
    req = LlmRequest(Tier.SMALL, prompt="x")
    router._gate_result(
        req,
        LlmResult(
            text="",
            cost_usd=None,
            turns_used=None,
            model="m",
            tier=Tier.SMALL,
            error="refused",
            paused=True,
        ),
        entered=0.0,
        transport=Transport.CLAUDE_P,
        routed="cloud",
        account=router.rung_account(Rung(Transport.CLAUDE_P, bare=True)),
    )
    assert records[0].features["account"] == "anthropic-api"
    assert records[0].features["gated"] is True


def test_openai_tool_allowlist_restricts_advertising_and_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.utils.llm import openai_tools, precis_tools
    from precis.utils.llm.router import _dispatch_openai_tools

    dispatched: list[str] = []

    def dispatch(name: str, args: dict[str, Any]) -> str:
        dispatched.append(name)
        return "read result"

    def loop(client: Any, **kwargs: Any) -> openai_tools.AgentLoopResult:
        assert {tool.name for tool in kwargs["tools"]} == {"get", "search"}
        assert kwargs["execute"]("put", {"kind": "job"}).startswith("[tool-error]")
        assert kwargs["execute"]("get", {"kind": "alert"}) == "read result"
        return openai_tools.AgentLoopResult(
            final_text="ok",
            turns_used=1,
            tool_calls_made=2,
            total_tokens=None,
            stop_reason="stop",
        )

    monkeypatch.setattr(precis_tools, "runtime_executor", lambda: dispatch)
    monkeypatch.setattr(openai_tools, "run_tool_loop", loop)
    result = _dispatch_openai_tools(
        LlmRequest(
            tier=Tier.FRONTIER,
            prompt="inspect halt",
            tools_needed=True,
            mcp_config="unused.json",
            local_url="http://127.0.0.1:11444/v1",
            openai_tool_allowlist=frozenset({"get", "search"}),
        ),
        "m",
    )
    assert result.text == "ok"
    assert dispatched == ["get"]


@pytest.mark.parametrize("cached_live", [None, False, True])
@pytest.mark.parametrize("probe_live", [False, True])
def test_summarizer_endpoint_live_does_not_block_behind_inflight_probe(
    monkeypatch: pytest.MonkeyPatch, cached_live: bool | None, probe_live: bool
) -> None:
    import threading

    url = router._summarizer_llama_swap_url()
    cache = {} if cached_live is None else {url: (0.0, cached_live)}
    monkeypatch.setattr(router, "_summarizer_probe_cache", cache)
    monkeypatch.setattr(router, "_summarizer_probe_inflight", set())
    monkeypatch.setattr(router, "_SUMMARIZER_PROBE_TIMEOUT_S", 10.0)
    monkeypatch.setattr(
        "precis.utils.llm.local_serving.served_locally", lambda model: False
    )
    monkeypatch.delenv("PRECIS_SUMMARIZE_LLM_URL", raising=False)
    chain = [Rung(Transport.LOCAL, model="summarizer"), Rung(Transport.CLAUDE_P)]
    entered = threading.Event()
    release = threading.Event()

    class _Conn:
        def __enter__(self) -> _Conn:
            return self

        def __exit__(self, *a: object) -> None:
            return None

    def slow_connect(*a: object, **k: object) -> _Conn:
        entered.set()
        assert release.wait(10)
        if not probe_live:
            raise ConnectionRefusedError
        return _Conn()

    connect = Mock(side_effect=slow_connect)
    monkeypatch.setattr(router.socket, "create_connection", connect)
    owner: list[bool] = []
    probe = threading.Thread(
        target=lambda: owner.append(router._summarizer_endpoint_live())
    )
    overlap_done = threading.Event()
    overlapping_result: list[list[Rung]] = []

    def route_while_probe_is_pending() -> None:
        overlapping_result.append(router._skip_unserved_local_rung(chain, "summarizer"))
        overlap_done.set()

    overlap = threading.Thread(target=route_while_probe_is_pending)
    probe.start()
    try:
        assert entered.wait(5)
        assert router._summarizer_probe_lock.acquire(blocking=False)
        router._summarizer_probe_lock.release()
        overlap.start()
        assert overlap_done.wait(5)
        assert overlapping_result == [chain]
    finally:
        release.set()
        probe.join(5)
        if overlap.ident is not None:
            overlap.join(5)
    assert owner == [probe_live]
    assert router._skip_unserved_local_rung(chain, "summarizer") == (
        chain if probe_live else chain[1:]
    )
    connect.assert_called_once()
