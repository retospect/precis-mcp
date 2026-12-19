"""Shadow routing over the availability evaluator (me8892398, Slice 4).

``decide()`` reads the raw pool rows through
:func:`precis.load.availability.evaluate_pools`: fresh quota urgency breaks
ties among equally qualified, equally admitted offerings, and never beats a
gate — pins, actual-vendor separation (me8891702), disabled offerings, lane
caps, per-offering AGY pools and shared-pool windows (me8891694). The lane
shadow (:func:`_lane_decide.shadow_stamp`) carries the same ledger and
leaves ``pick_lane`` alone.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from precis.load.overlay import DisplayOverlay, OfferingOverlay
from precis.plans import lanes as lanes_mod
from precis.plans.lanes import ANY_CLASS, Lane
from precis.utils.llm import accounts, decide
from precis.utils.llm.accounts import Pool
from precis.utils.llm.policy import Requirement
from precis.utils.llm.router import Tier
from precis.workers.job_types import _lane_decide as ld
from tests._lane_rows import _account_of

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
H5 = 18_000
WEEK = 604_800

QUICK = (80.0, 30.0)  # +0.91 use quickly
SPARING = (10.0, 90.0)  # -0.70 use sparingly


def _pool(
    key: str,
    left: float,
    window_left: float,
    *,
    seconds: int = WEEK,
    age: timedelta = timedelta(minutes=5),
    **kw: Any,
) -> Pool:
    base: dict[str, Any] = dict(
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
        reported_at=NOW - age,
        source="provider",
        confidence=None,
        reset_rule=f"rolling:{seconds}",
        resets_at=NOW + timedelta(seconds=seconds * window_left / 100),
        expires_at=None,
        parked_until=None,
        stale=False,
    )
    base.update(kw)
    return Pool(**base)


def _lane(name: str, vendor: str, models: tuple[str, ...], **kw: Any) -> Lane:
    return Lane(
        name=name,
        adapter=kw.pop("adapter", name),
        credential_pool="subscription",
        cap=kw.pop("cap", 2),
        task_classes=frozenset({ANY_CLASS}),
        vendor=vendor,
        models=models,
        **kw,
    )


def _offering(
    model: str, account: str, pools: tuple[str, ...], *, provider: str = "", **kw: Any
) -> decide.Offering:
    return decide.Offering(
        decide.offering_key(model, account, account),
        model,
        provider=provider or account,
        account=account,
        adapter=account,
        billing="subscription",
        capacity_class="subscription",
        locality="cloud",
        pool_keys=pools,
        lane=account,
        capability={"task:*": 1},
        **kw,
    )


def _ledger(
    offerings: tuple[decide.Offering, ...],
    pools: tuple[Pool, ...],
    *,
    vendors: dict[str, str] | None = None,
    overlay: DisplayOverlay | None = None,
    extra: dict[str, accounts.Pacing] | None = None,
    disabled: frozenset[str] = frozenset(),
) -> decide.Ledger:
    """A ledger the way ``ledger_from_store`` builds it: pacing beside the
    raw rows it came from."""
    names = sorted({o.account or "" for o in offerings})
    accts = {
        n: _account_of(
            _lane(n, (vendors or {}).get(n, n), (), enabled=n not in disabled), 0
        )
        for n in names
    }
    raw = {p.provider: p for p in pools}
    paced: dict[str, accounts.Pacing] = {
        k: accounts.pacing(p, NOW) for k, p in raw.items()
    }
    paced.update(extra or {})
    return decide.Ledger(
        offerings,
        accts,
        paced,
        frozenset(),
        NOW,
        raw_pools=raw,
        overlay=overlay,
    )


def _decide(ledger: decide.Ledger, **kw: Any) -> decide.Decision:
    req = decide.SliceRequest("code", **kw)
    return decide.decide(req, Requirement(Tier.SMALL), ledger, "shadow")


def _overlay(*rows: tuple[str, tuple[str, ...], str]) -> DisplayOverlay:
    return DisplayOverlay(
        version=1,
        offerings=tuple(
            OfferingOverlay(
                key=key,
                label=key,
                provider="p",
                model=key.split("@", 1)[0],
                effort=None,
                cleverness_rank=i + 1,
                billing="subscription",
                pools=pools,
                vendor_class=vendor,
            )
            for i, (key, pools, vendor) in enumerate(rows)
        ),
        source="test",
    )


def _reasons(d: decide.Decision) -> dict[str, str]:
    return {r.offering_key: r.reason for r in d.rejected}


# ── 1. urgency tie-break inside a tier ─────────────────────────────────


def _pair(a: tuple[float, float], b: tuple[float, float]) -> decide.Decision:
    offerings = (
        _offering("model-a", "alpha", ("llm:alpha:weekly",)),
        _offering("model-b", "beta", ("llm:beta:weekly",)),
    )
    pools = (_pool("llm:alpha:weekly", *a), _pool("llm:beta:weekly", *b))
    return _decide(_ledger(offerings, pools))


def test_higher_fresh_urgency_wins_and_flipping_the_pools_flips_the_pick() -> None:
    d = _pair(QUICK, SPARING)
    assert d.chosen is not None and d.chosen.model == "model-a"
    tele = d.explain()["availability"]
    assert tele["binding_pool"] == "llm:alpha:weekly"
    assert tele["binding_urgency"] == pytest.approx(0.909, abs=1e-3)
    assert tele["advice"] == "use quickly" and tele["admission"] == "open"
    assert tele["binding_freshness"] == "fresh"
    flipped = _pair(SPARING, QUICK)
    assert flipped.chosen is not None and flipped.chosen.model == "model-b"
    ranked = flipped.explain()["ranked"]
    assert ranked[1]["availability"]["advice"] == "use sparingly"
    assert ranked[1]["availability"]["binding_urgency"] == pytest.approx(
        -0.70, abs=1e-2
    )


def test_urgency_beats_the_raw_remaining_share() -> None:
    """50% left with 10% of the window (+1.14) outranks 90% left with 95%
    of it (-0.04): the remaining share alone would pick the other."""
    d = _pair((50.0, 10.0), (90.0, 95.0))
    assert d.chosen is not None and d.chosen.model == "model-a"


def test_without_raw_pools_the_ranking_is_unchanged() -> None:
    offerings = (
        _offering("model-a", "alpha", ("llm:alpha:weekly",)),
        _offering("model-b", "beta", ("llm:beta:weekly",)),
    )
    pools = (_pool("llm:alpha:weekly", 50.0, 10.0), _pool("llm:beta:weekly", 90, 95))
    ledger = dataclasses.replace(_ledger(offerings, pools), raw_pools={})
    d = _decide(ledger)
    assert d.chosen is not None and d.chosen.model == "model-b"  # deficit order
    assert "availability" not in d.explain()


# ── 2. stale / idle / reset never beat fresh positive urgency ──────────


@pytest.mark.parametrize(
    ("key", "kw"),
    [
        ("llm:alpha:weekly", {"stale": True, "age": timedelta(hours=3)}),  # stale
        ("llm:codex:weekly", {"stale": True, "age": timedelta(hours=3)}),  # idle
    ],
)
def test_a_non_fresh_window_does_not_beat_fresh_positive_urgency(
    key: str, kw: dict[str, Any]
) -> None:
    account = key.split(":")[1]
    offerings = (
        _offering("model-a", account, (key,)),
        _offering("model-b", "beta", ("llm:beta:weekly",)),
    )
    pools = (_pool(key, *QUICK, **kw), _pool("llm:beta:weekly", 60.0, 30.0))
    d = _decide(_ledger(offerings, pools))
    assert d.chosen is not None and d.chosen.model == "model-b"
    by_model = {r["model"]: r for r in d.explain()["ranked"]}
    stale = by_model["model-a"]["availability"]
    assert stale["binding_urgency"] is None and stale["advice"] is None
    assert stale["binding_freshness"] == ("idle" if account == "codex" else "stale")


def test_a_reset_window_does_not_beat_fresh_positive_urgency() -> None:
    offerings = (
        _offering("model-a", "alpha", ("llm:alpha:weekly",)),
        _offering("model-b", "beta", ("llm:beta:weekly",)),
    )
    ended = _pool("llm:alpha:weekly", 80.0, 30.0, resets_at=NOW - timedelta(hours=1))
    pools = (ended, _pool("llm:beta:weekly", 60.0, 30.0))
    d = _decide(_ledger(offerings, pools))
    assert d.chosen is not None and d.chosen.model == "model-b"
    ranked = {r["model"]: r for r in d.explain()["ranked"]}
    assert ranked["model-a"]["availability"]["binding_freshness"] == "reset"


# ── 3. pins are never overridden ───────────────────────────────────────


def test_a_pin_on_the_sparing_offering_is_kept() -> None:
    offerings = (
        _offering("model-a", "alpha", ("llm:alpha:weekly",)),
        _offering("model-b", "beta", ("llm:beta:weekly",)),
    )
    pools = (_pool("llm:alpha:weekly", *QUICK), _pool("llm:beta:weekly", *SPARING))
    d = _decide(_ledger(offerings, pools), model="model-b")
    assert d.pinned and d.reason == "pinned"
    assert d.chosen is not None and d.chosen.model == "model-b"
    # The free ranking still runs beside the pin and prefers the other.
    assert d.ranked[0].offering.model == "model-a"


# ── 4. actual vendor separation (me8891702) ────────────────────────────

AGY_CLAUDE = "claude-sonnet-5-5-high@agy/agy"
AGY_GEMINI = "gemini-4-neon-high@agy/agy"
AGY_ALL = (
    "llm:agy:3p5h",
    "llm:agy:3pweekly",
    "llm:agy:gemini5h",
    "llm:agy:geminiweekly",
)
AGY_OVERLAY = _overlay(
    (AGY_CLAUDE, ("llm:agy:3p5h", "llm:agy:3pweekly"), "claude"),
    (AGY_GEMINI, ("llm:agy:gemini5h", "llm:agy:geminiweekly"), "google"),
)


def _agy_pools(
    claude: tuple[float, float] = QUICK, gemini: tuple[float, float] = QUICK
) -> tuple[Pool, ...]:
    return (
        _pool("llm:agy:3p5h", 100.0, 10.0, seconds=H5),
        _pool("llm:agy:3pweekly", *claude),
        _pool("llm:agy:gemini5h", 100.0, 10.0, seconds=H5),
        _pool("llm:agy:geminiweekly", *gemini),
    )


def test_excluding_anthropic_drops_claude_on_every_program() -> None:
    offerings = (
        _offering("claude-sonnet-5-5", "claude-sub", ("llm:claude-sub:7d",)),
        _offering("claude-sonnet-5-5-high", "agy", AGY_ALL, provider="google"),
        _offering("gpt-6.2-sol", "codex", ("llm:codex:weekly",), provider="openai"),
    )
    pools = (
        _pool("llm:claude-sub:7d", *QUICK),
        *_agy_pools(claude=(50.0, 10.0)),  # +1.14: the most urgent offering
        _pool("llm:codex:weekly", *SPARING),
    )
    ledger = _ledger(offerings, pools, vendors={"agy": "google"}, overlay=AGY_OVERLAY)
    d = _decide(ledger, exclude_vendor="anthropic")
    assert d.chosen is not None and d.chosen.model == "gpt-6.2-sol"
    reasons = _reasons(d)
    assert reasons["claude-sonnet-5-5@claude-sub/claude-sub"] == (
        "vendor anthropic excluded by request"
    )
    assert reasons["claude-sonnet-5-5-high@agy/agy"] == (
        "vendor anthropic excluded by request"
    )


def test_actual_vendor_reads_the_model_without_an_overlay() -> None:
    agy_claude = _offering("claude-opus-5-5-high", "agy", AGY_ALL, provider="google")
    assert decide.actual_vendor(agy_claude) == "anthropic"
    gemini = _offering("gemini-4-carbon", "agy", AGY_ALL, provider="google")
    assert decide.actual_vendor(gemini) == "google"
    # Excluding the program's lane vendor does not drop another vendor's model.
    ledger = _ledger((agy_claude,), _agy_pools())
    d = _decide(ledger, exclude_vendor="google")
    assert d.chosen is not None and d.chosen.model == "claude-opus-5-5-high"


# ── 5. disabled offerings, accounts and lane caps ──────────────────────


def test_disabled_offering_account_and_full_lane_reject_despite_urgency() -> None:
    hot = (50.0, 10.0)  # +1.14
    offerings = (
        _offering("model-a", "alpha", ("llm:alpha:weekly",), enabled=False),
        _offering("model-b", "beta", ("llm:beta:weekly",)),
        _offering("model-c", "gamma", ("llm:gamma:weekly", "lane:gamma:cap")),
        _offering("model-d", "delta", ("llm:delta:weekly",)),
    )
    pools = (
        _pool("llm:alpha:weekly", *hot),
        _pool("llm:beta:weekly", *hot),
        _pool("llm:gamma:weekly", *hot),
        _pool("llm:delta:weekly", *SPARING),
    )
    cap = {"lane:gamma:cap": accounts.Pacing("exhausted", 1.0, 1.0, None, None)}
    ledger = _ledger(offerings, pools, extra=cap, disabled=frozenset({"beta"}))
    d = _decide(ledger)
    assert d.chosen is not None and d.chosen.model == "model-d"
    reasons = _reasons(d)
    assert reasons["model-a@alpha/alpha"] == "offering or account disabled"
    assert reasons["model-b@beta/beta"] == "offering or account disabled"
    assert reasons["model-c@gamma/gamma"] == "pool exhausted"


# ── 6. per-offering AGY pools: no account-wide cross-bleed ─────────────


def test_exhausted_gemini_buckets_leave_agy_claude_open() -> None:
    offerings = (
        _offering("claude-sonnet-5-5-high", "agy", AGY_ALL, provider="google"),
        _offering("gemini-4-neon-high", "agy", AGY_ALL, provider="google"),
    )
    pools = (
        _pool("llm:agy:3p5h", 100.0, 10.0, seconds=H5),
        _pool("llm:agy:3pweekly", *SPARING),
        _pool("llm:agy:gemini5h", 0.0, 50.0, seconds=H5),
        _pool("llm:agy:geminiweekly", 0.0, 50.0),
    )
    d = _decide(_ledger(offerings, pools, overlay=AGY_OVERLAY))
    assert d.chosen is not None and d.chosen.model == "claude-sonnet-5-5-high"
    assert _reasons(d)[AGY_GEMINI] == "pool exhausted"
    tele = d.explain()["availability"]
    assert tele["binding_pool"] == "llm:agy:3pweekly"
    # Without the overlay both draw on the account's four buckets: the
    # exhausted Gemini window bleeds into the Claude offering too.
    bled = _decide(_ledger(offerings, pools))
    assert bled.chosen is None


def test_resolver_keeps_synthetic_keys_and_falls_back() -> None:
    o = _offering(
        "gemini-4-neon-high", "agy", (*AGY_ALL, "lane:agy:cap"), provider="google"
    )
    assert decide.resolve_pool_keys(o, AGY_OVERLAY) == (
        "llm:agy:gemini5h",
        "llm:agy:geminiweekly",
        "lane:agy:cap",
    )
    assert decide.resolve_pool_keys(o, None) == o.pool_keys
    broken = DisplayOverlay(1, (), "test", error="overlay missing")
    assert decide.resolve_pool_keys(o, broken) == o.pool_keys
    other = _offering("model-x", "agy", AGY_ALL)
    assert decide.resolve_pool_keys(other, AGY_OVERLAY) == AGY_ALL


# ── 7. shared pools and nested windows ─────────────────────────────────

SHARED = ("llm:claude-sub:5h", "llm:claude-sub:7d")


def _shared(five_h: tuple[float, float]) -> decide.Decision:
    offerings = (
        _offering("claude-opus-5-5", "claude-sub", SHARED),
        _offering("claude-sonnet-5-5", "claude-sub", SHARED),
        _offering("gpt-6.2-sol", "codex", ("llm:codex:weekly",)),
    )
    pools = (
        _pool("llm:claude-sub:5h", *five_h, seconds=H5),
        _pool("llm:claude-sub:7d", *QUICK),
        _pool("llm:codex:weekly", *SPARING),
    )
    return _decide(_ledger(offerings, pools))


def test_an_empty_short_window_throttles_both_sharing_offerings() -> None:
    d = _shared((0.0, 40.0))
    assert d.chosen is not None and d.chosen.model == "gpt-6.2-sol"
    reasons = _reasons(d)
    for model in ("claude-opus-5-5", "claude-sonnet-5-5"):
        assert reasons[f"{model}@claude-sub/claude-sub"] == (
            "pool throttled (llm:claude-sub:5h)"
        )


def test_use_on_the_shared_window_shows_on_both_offerings() -> None:
    before = {r["model"]: r for r in _shared((100.0, 10.0)).explain()["ranked"]}
    after = {r["model"]: r for r in _shared((40.0, 50.0)).explain()["ranked"]}
    for ranked in (before, after):
        opus = ranked["claude-opus-5-5"]["availability"]
        sonnet = ranked["claude-sonnet-5-5"]["availability"]
        assert opus == sonnet
    assert before["claude-opus-5-5"]["availability"]["binding_pool"] == (
        "llm:claude-sub:7d"
    )
    spent = after["claude-opus-5-5"]["availability"]
    # Shared 5h burn (-0.13) smoothly damps weekly urgency (+0.91 -> +0.78) on both offerings.
    assert spent["binding_pool"] == "llm:claude-sub:7d"
    assert (
        spent["binding_urgency"]
        < before["claude-opus-5-5"]["availability"]["binding_urgency"]
    )


# ── 8. the lane shadow stamp ───────────────────────────────────────────

SUB = _lane(
    "claude-sub", "anthropic", ("claude-sonnet-5-5",), adapter="claude_p", cap=2
)
AGY = _lane("agy", "google", ("gemini-4-neon-high", "claude-sonnet-5-5-high"))
TABLE = (SUB, AGY)
STAMP_POOLS = (
    _pool("llm:claude-sub:5h", 100.0, 10.0, seconds=H5),
    _pool("llm:claude-sub:7d", *SPARING),
    _pool("llm:agy:3p5h", 100.0, 10.0, seconds=H5),
    _pool("llm:agy:3pweekly", *QUICK),
    _pool("llm:agy:gemini5h", 0.0, 50.0, seconds=H5),
    _pool("llm:agy:geminiweekly", 0.0, 50.0),
)


@pytest.fixture
def stood(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Shadow mode on, the two-lane table stood with its pools and overlay."""
    from precis.load import overlay_store

    monkeypatch.setattr(decide, "mode_for", lambda kind: "shadow")
    rows = [
        _account_of(SUB, 0, pools=SHARED),
        _account_of(AGY, 1, pools=AGY_ALL),
    ]
    monkeypatch.setattr(accounts, "list_accounts", lambda store: list(rows))
    monkeypatch.setattr(accounts, "list_pools", lambda store: list(STAMP_POOLS))
    state: dict[str, Any] = {"overlay": AGY_OVERLAY}
    monkeypatch.setattr(overlay_store, "read_overlay", lambda store: state["overlay"])
    return state


def _stamp(**kw: Any) -> dict[str, Any] | None:
    base: dict[str, Any] = dict(
        task_class="code",
        table=TABLE,
        site="submit",
        picked=("claude-sub", "claude-sonnet-5-5"),
        counts={},
        backoffs={},
        now=NOW,
    )
    base.update(kw)
    return ld.shadow_stamp(object(), **base)


def test_stamp_carries_raw_pools_overlay_and_telemetry(stood: dict[str, Any]) -> None:
    live = lanes_mod.pick_lane(None, "code", lanes=TABLE, counts={}, backoff={})
    stamp = _stamp()
    assert stamp is not None
    assert stamp["chosen"]["key"] == AGY_CLAUDE
    assert stamp["availability"]["binding_pool"] == "llm:agy:3pweekly"
    assert stamp["availability"]["advice"] == "use quickly"
    assert stamp["agree"] is False and stamp["lane_match"] is False
    assert stamp["executed"] == "legacy"
    reasons = {r["offering_key"]: r["reason"] for r in stamp["rejected"]}
    assert reasons[AGY_GEMINI] == "pool exhausted"
    # The live pick is the table's, untouched by the shadow.
    assert lanes_mod.pick_lane(None, "code", lanes=TABLE, counts={}, backoff={}) == (
        live
    )
    assert live is not None and live.name == "claude-sub"


def test_stamp_honours_pins_vendor_and_caps(stood: dict[str, Any]) -> None:
    pinned = _stamp(model_pin="claude-sonnet-5-5")
    assert pinned is not None and pinned["pinned"] is True
    assert pinned["chosen"]["key"] == "claude-sonnet-5-5@claude_p/claude-sub"
    excluded = _stamp(exclude_vendor="anthropic", task_class="review")
    assert excluded is not None
    assert excluded["chosen"] is None
    reasons = {r["offering_key"]: r["reason"] for r in excluded["rejected"]}
    assert reasons[AGY_CLAUDE] == "vendor anthropic excluded by request"
    full = _stamp(counts={"agy": 2})
    assert full is not None
    assert full["chosen"]["key"] == "claude-sonnet-5-5@claude_p/claude-sub"
    reasons = {r["offering_key"]: r["reason"] for r in full["rejected"]}
    assert reasons[AGY_CLAUDE] == "pool exhausted"


def test_stamp_fails_open_on_a_broken_overlay_or_evaluator(
    stood: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    stood["overlay"] = DisplayOverlay(1, (), "test", error="overlay missing")
    stamp = _stamp()
    assert stamp is not None  # account-wide pools: AGY bleeds, claude-sub runs
    assert stamp["chosen"]["key"] == "claude-sonnet-5-5@claude_p/claude-sub"
    from precis.load import availability

    monkeypatch.setattr(availability, "evaluate_pools", lambda *a, **k: 1 / 0)
    assert _stamp() is not None
    monkeypatch.setattr(decide, "decide", lambda *a, **k: 1 / 0)
    assert _stamp() is None


def test_missing_required_pool_suppresses_positive_urgency_rank_boost() -> None:
    """An offering missing one of its required windows must not outrank a
    complete fresh sibling via the remaining window's positive urgency."""
    incomplete = _offering(
        "model-a",
        "codex",
        ("llm:codex:5h", "llm:codex:weekly"),
        provider="openai",
    )
    complete = _offering(
        "model-b",
        "agy",
        ("llm:agy:gemini5h", "llm:agy:geminiweekly"),
        provider="google",
    )
    # codex:5h is MISSING; codex:weekly is fresh at +0.91.
    # agy has both windows fresh at +0.40 (80% left, 50% time left).
    pools = (
        _pool("llm:codex:weekly", 80, 30),
        _pool("llm:agy:gemini5h", 80, 50, seconds=H5),
        _pool("llm:agy:geminiweekly", 80, 50),
    )
    decision = _decide(_ledger((incomplete, complete), pools))
    assert decision.chosen is not None
    assert decision.chosen.key == complete.key
