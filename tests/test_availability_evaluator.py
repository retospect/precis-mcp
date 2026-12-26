"""The pure model-availability evaluator (me8892398): admission, freshness
and urgency per window, and the most restrictive window per offering."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from precis.load import availability as av
from precis.load.availability import evaluate_availability, evaluate_window
from precis.load.overlay import (
    DisplayOverlay,
    OfferingOverlay,
    default_overlay_payload,
    empty_overlay,
    parse_overlay_json,
)
from precis.utils.llm.accounts import Pool

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
H5 = 18_000
WEEK = 604_800


def _pool(
    key: str,
    *,
    left: float | None = None,
    window_left: float | None = None,
    seconds: int = WEEK,
    age: timedelta = timedelta(minutes=5),
    stale: bool = False,
    **kw: Any,
) -> Pool:
    """A percent pool with ``left`` percent of credits and ``window_left``
    percent of a rolling window of ``seconds`` still to run."""
    resets = (
        NOW + timedelta(seconds=seconds * window_left / 100)
        if window_left is not None
        else None
    )
    base: dict[str, Any] = dict(
        provider=key,
        capacity=1,
        refill_per_sec=1.0,
        tokens=1.0,
        daily_cap=None,
        cls="llm-api",
        unit="percent",
        limit_reported=100.0 if left is not None else None,
        used_reported=100.0 - left if left is not None else None,
        remaining_reported=left,
        reported_at=NOW - age if left is not None else None,
        source="provider" if left is not None else None,
        confidence=None,
        reset_rule=f"rolling:{seconds}",
        resets_at=resets,
        expires_at=None,
        parked_until=None,
        stale=stale,
    )
    base.update(kw)
    return Pool(**base)


def _offering(key: str, pools: tuple[str, ...], **kw: Any) -> OfferingOverlay:
    model = key.split("@", 1)[0]
    base: dict[str, Any] = dict(
        key=key,
        label=model,
        provider="p",
        model=model,
        effort=None,
        cleverness_rank=1,
        billing="subscription",
        pools=pools,
    )
    base.update(kw)
    return OfferingOverlay(**base)


def _overlay(*offerings: OfferingOverlay) -> DisplayOverlay:
    return DisplayOverlay(version=1, offerings=offerings, source="test")


# ── one window: the counterexamples ─────────────────────────────────────


def test_little_left_late_in_a_5h_window_is_open_and_use_sparingly() -> None:
    w = evaluate_window(_pool("llm:x:5h", left=10, window_left=90, seconds=H5), NOW)
    assert (w.admission, w.freshness, w.cadence) == ("open", "fresh", "5h")
    assert w.urgency == pytest.approx(-0.6957, abs=1e-3)
    assert w.advice == av.USE_SPARINGLY
    assert w.admitted_by_class == {
        "background": True,
        "deliverable": True,
        "interactive": True,
    }


def test_near_cap_before_the_drain_window_holds_background_only() -> None:
    w = evaluate_window(_pool("llm:x:7d", left=5, window_left=5), NOW)
    assert w.pacing_state == "ahead"
    assert w.admission == "held-bg"
    assert w.admitted_by_class["background"] is False
    assert w.admitted_by_class["deliverable"] is True
    assert w.admitted_by_class["interactive"] is True
    assert w.urgency is None and w.advice is None
    assert w.retry_at is not None


@pytest.mark.parametrize(
    ("left", "window_left", "urgency", "advice"),
    [
        (80, 30, 0.9091, av.USE_QUICKLY),
        (50, 10, 1.1429, av.USE_QUICKLY),
        (2, 1, 0.0385, av.ON_PACE),
    ],
)
def test_weekly_urgency_and_bands(
    left: float, window_left: float, urgency: float, advice: str
) -> None:
    w = evaluate_window(_pool("llm:x:7d", left=left, window_left=window_left), NOW)
    assert (w.admission, w.freshness, w.cadence) == ("open", "fresh", "weekly")
    assert w.credits_remaining_pct == pytest.approx(left)
    assert w.time_remaining_pct == pytest.approx(window_left)
    assert w.urgency == pytest.approx(urgency, abs=1e-3)
    assert w.advice == advice


def test_exhausted_closes_every_class() -> None:
    w = evaluate_window(_pool("llm:x:7d", left=0, window_left=50), NOW)
    assert w.admission == "exhausted"
    assert not any(w.admitted_by_class.values())
    assert w.urgency is None and w.advice is None


# ── freshness: four ways a figure is not fresh ──────────────────────────


def test_an_overdue_active_probe_is_stale_and_gives_no_advice() -> None:
    w = evaluate_window(
        _pool(
            "llm:agy:3pweekly",
            left=80,
            window_left=30,
            age=timedelta(hours=5),
            stale=True,
        ),
        NOW,
    )
    assert (w.probe_mode, w.freshness) == ("active", "stale")
    assert w.age_s == pytest.approx(5 * 3600)
    assert w.admission == "open" and w.urgency is None and w.advice is None


def test_a_quiet_passive_codex_source_is_idle_and_gives_no_advice() -> None:
    w = evaluate_window(
        _pool(
            "llm:codex:weekly",
            left=80,
            window_left=30,
            age=timedelta(hours=9),
            stale=True,
        ),
        NOW,
    )
    assert (w.probe_mode, w.freshness) == ("passive", "idle")
    assert w.credits_remaining_pct == pytest.approx(80)
    assert w.urgency is None and w.advice is None


def test_a_window_past_its_reset_reads_reset() -> None:
    pool = _pool("llm:x:5h", left=40, seconds=H5, resets_at=NOW - timedelta(minutes=1))
    w = evaluate_window(pool, NOW)
    assert w.freshness == "reset"
    assert w.time_remaining_pct is None
    assert w.urgency is None and w.advice is None


@pytest.mark.parametrize("key", ["llm:devin:sessions", "llm:kimi:monthly"])
def test_an_unprobed_pool_is_unknown(key: str) -> None:
    w = evaluate_window(_pool(key, stale=True, reset_rule=None), NOW)
    assert w.freshness == "unknown"
    assert w.admission == "open" and w.credits_remaining_pct is None
    assert w.age_s is None and w.urgency is None


@pytest.mark.parametrize(
    ("rule", "cadence"),
    [
        ("rolling:18000", "5h"),
        ("rolling:604800", "weekly"),
        ("rolling:172800", "2d"),
        ("rolling:90", "rolling"),
        ("calendar:monthly:1:00:00@UTC", "monthly"),
        ("expires:2027-01-01T00:00:00Z", "expires"),
        ("garbage", None),
    ],
)
def test_cadence_labels(rule: str, cadence: str | None) -> None:
    assert evaluate_window(_pool("llm:x:y", reset_rule=rule), NOW).cadence == cadence


def test_a_calendar_window_has_no_time_share_so_no_urgency() -> None:
    pool = _pool(
        "llm:x:m",
        left=80,
        reset_rule="calendar:monthly:1:00:00@UTC",
        resets_at=NOW + timedelta(days=3),
    )
    w = evaluate_window(pool, NOW)
    assert w.freshness == "fresh" and w.time_remaining_pct is None
    assert w.urgency is None and w.advice is None


# ── one offering: the binding window ────────────────────────────────────


def test_a_dry_5h_inside_a_full_week_is_throttled_and_binds_on_the_5h() -> None:
    five = _pool(
        "llm:x:5h",
        left=0,
        seconds=H5,
        resets_at=NOW + timedelta(hours=4),
        parked_until=NOW + timedelta(hours=1),
    )
    week = _pool("llm:x:7d", left=80, seconds=WEEK, resets_at=NOW + timedelta(hours=2))
    o = _offering("m@a/x", ("llm:x:5h", "llm:x:7d"))
    (row,) = evaluate_availability(_overlay(o), [five, week], NOW).rows
    assert row.admission == "throttled"
    assert not any(row.admitted_by_class.values())
    assert row.binding_pool == "llm:x:5h" and row.binding_cadence == "5h"
    assert row.binding_resets_at == NOW + timedelta(hours=4)
    assert row.earliest_reset == NOW + timedelta(hours=2)
    assert row.blocking_retry_at == NOW + timedelta(hours=1)
    assert len({row.binding_resets_at, row.earliest_reset, row.blocking_retry_at}) == 3
    assert row.advice is None


def test_both_windows_dry_is_plain_exhausted() -> None:
    five = _pool("llm:x:5h", left=0, window_left=50, seconds=H5)
    week = _pool("llm:x:7d", left=0, window_left=50)
    o = _offering("m@a/x", ("llm:x:5h", "llm:x:7d"))
    (row,) = evaluate_availability(_overlay(o), [five, week], NOW).rows
    assert row.admission == "exhausted"
    # The window that stays closed longest binds.
    assert row.binding_pool == "llm:x:7d"


def test_short_negative_urgency_smoothly_damps_weekly_urgency() -> None:
    # Weekly +0.18 damped softly by a warm 5h (-0.11 -> +0.07, still weekly).
    warm_5h = _pool("llm:x:5h", left=40, window_left=50, seconds=H5)
    week_mild = _pool("llm:x:7d", left=86, window_left=69)
    o = _offering("m@a/x", ("llm:x:7d", "llm:x:5h"))
    (row_warm,) = evaluate_availability(_overlay(o), [warm_5h, week_mild], NOW).rows
    assert row_warm.admission == "open"
    assert row_warm.binding_pool == "llm:x:7d"
    assert row_warm.binding_urgency == pytest.approx(0.1809 - 0.1333, abs=1e-2)
    assert row_warm.advice == av.ON_PACE
    assert row_warm.binding_freshness == "fresh"
    assert {w.pool_key for w in row_warm.windows} == {"llm:x:5h", "llm:x:7d"}

    # Weekly +0.18 dragged negative by a nearly-dry 5h (-0.70 -> -0.51, binds 5h).
    hot_5h = _pool("llm:x:5h", left=10, window_left=90, seconds=H5)
    (row_hot,) = evaluate_availability(_overlay(o), [hot_5h, week_mild], NOW).rows
    assert row_hot.admission == "open"
    assert row_hot.binding_pool == "llm:x:5h"
    assert row_hot.binding_urgency == pytest.approx(0.1809 - 0.6957, abs=1e-2)
    assert row_hot.advice == av.USE_SPARINGLY

    # Large weekly surplus (+0.91) + nearly-dry 5h (-0.70) cools from USE_QUICKLY
    # to ON_PACE (+0.21) instead of jumping straight negative.
    week_high = _pool("llm:x:7d", left=80, window_left=30)
    (row_cool,) = evaluate_availability(_overlay(o), [hot_5h, week_high], NOW).rows
    assert row_cool.binding_pool == "llm:x:7d"
    assert row_cool.binding_urgency == pytest.approx(0.9091 - 0.6957, abs=1e-2)
    assert row_cool.advice == av.ON_PACE

    # When weekly is already negative, take the tighter of the two (no double penalty).
    week_neg = _pool("llm:x:7d", left=30, window_left=50)  # -0.2667
    (row_both_neg,) = evaluate_availability(_overlay(o), [hot_5h, week_neg], NOW).rows
    assert row_both_neg.binding_pool == "llm:x:5h"
    assert row_both_neg.binding_urgency == pytest.approx(-0.6957, abs=1e-3)
    assert row_both_neg.advice == av.USE_SPARINGLY


def test_a_missing_window_suppresses_use_quickly() -> None:
    week = _pool("llm:x:7d", left=80, window_left=30)
    o = _offering("m@a/x", ("llm:x:5h", "llm:x:7d"))
    (row,) = evaluate_availability(_overlay(o), [week], NOW).rows
    assert row.missing_pools == ("llm:x:5h",)
    assert row.binding_pool == "llm:x:7d"
    assert row.binding_urgency == pytest.approx(0.909, abs=1e-3)
    assert row.advice is None


def test_a_stale_sibling_binds_over_positive_urgency() -> None:
    five = _pool(
        "llm:agy:3p5h",
        left=90,
        window_left=50,
        seconds=H5,
        age=timedelta(hours=4),
        stale=True,
    )
    week = _pool("llm:agy:3pweekly", left=80, window_left=30)
    o = _offering("m@agy/agy", ("llm:agy:3p5h", "llm:agy:3pweekly"))
    (row,) = evaluate_availability(_overlay(o), [five, week], NOW).rows
    assert row.binding_pool == "llm:agy:3p5h"
    assert row.binding_freshness == "stale"
    assert row.binding_age_s == pytest.approx(4 * 3600)
    assert row.binding_urgency is None and row.advice is None


def test_negative_urgency_still_binds_beside_a_stale_sibling() -> None:
    five = _pool("llm:x:5h", left=10, window_left=90, seconds=H5)
    week = _pool("llm:x:7d", left=80, window_left=30, stale=True)
    o = _offering("m@a/x", ("llm:x:5h", "llm:x:7d"))
    (row,) = evaluate_availability(_overlay(o), [five, week], NOW).rows
    assert row.binding_pool == "llm:x:5h" and row.advice == av.USE_SPARINGLY


def test_held_background_beats_open_and_keeps_its_own_retry() -> None:
    five = _pool("llm:x:5h", left=10, window_left=90, seconds=H5)
    week = _pool("llm:x:7d", left=5, window_left=5)
    o = _offering("m@a/x", ("llm:x:5h", "llm:x:7d"))
    (row,) = evaluate_availability(_overlay(o), [five, week], NOW).rows
    assert row.admission == "held-bg"
    assert row.admitted_by_class == {
        "background": False,
        "deliverable": True,
        "interactive": True,
    }
    assert row.binding_pool == "llm:x:7d" and row.advice is None
    assert week.resets_at is not None
    assert row.blocking_retry_at == week.resets_at - timedelta(hours=6)


@pytest.mark.parametrize(
    ("billing", "price", "token"),
    [
        ("local", None, "local"),
        ("free", None, "free"),
        ("metered", "$3/Mtok", "$3/Mtok"),
    ],
)
def test_a_poolless_offering_is_open_with_its_status_token(
    billing: str, price: str | None, token: str
) -> None:
    o = _offering("m@a/x", (), billing=billing, price_label=price)
    (row,) = evaluate_availability(_overlay(o), {}, NOW, include_all=True).rows
    assert row.admission == "open" and all(row.admitted_by_class.values())
    assert row.status_token == token
    assert row.binding_pool is None and row.binding_freshness == "unknown"
    assert row.advice is None and av.admission_text(row) == token


def test_fmt_ctx_and_open_free_metered_status_with_pool_row() -> None:
    assert av.fmt_ctx(None) == "-"
    assert av.fmt_ctx(1_000_000) == "1M"
    assert av.fmt_ctx(1_050_000) == "1.05M"
    assert av.fmt_ctx(262_144) == "262k"
    assert av.fmt_ctx(131_072) == "131k"

    pool = _pool("llm:devin:sessions", left=None, window_left=None, reset_rule=None)
    free_o = _offering(
        "swe-2-1-max@devin_tree/devin", ("llm:devin:sessions",), billing="free"
    )
    (free_row,) = evaluate_availability(
        _overlay(free_o), {"llm:devin:sessions": pool}, NOW
    ).rows
    assert free_row.admission == "open" and av.admission_text(free_row) == "free"

    paid_o = _offering(
        "claude-fable-5-2-max@devin_tree/devin",
        ("llm:devin:acu",),
        billing="metered",
        price_label="$8/$40 per 1M",
    )
    acu = _pool("llm:devin:acu", left=None, window_left=None, reset_rule=None)
    (paid_row,) = evaluate_availability(
        _overlay(paid_o), {"llm:devin:acu": acu}, NOW, include_all=True
    ).rows
    assert (
        paid_row.admission == "open" and av.admission_text(paid_row) == "$8/$40 per 1M"
    )


# ── the report ──────────────────────────────────────────────────────────


def _mixed() -> DisplayOverlay:
    return _overlay(
        _offering("b@a/x", ("llm:x:7d",), cleverness_rank=2),
        _offering("a@a/x", ("llm:x:7d",), cleverness_rank=2),
        _offering("c@a/x", (), cleverness_rank=1, billing="local"),
        _offering("d@a/x", (), cleverness_rank=3, billing="metered"),
    )


def test_owned_billing_is_the_default_and_rows_sort_by_rank_then_key() -> None:
    rep = evaluate_availability(_mixed(), {}, NOW)
    assert rep.billing == av.OWNED_BILLING
    assert [r.key for r in rep.rows] == ["c@a/x", "a@a/x", "b@a/x"]


def test_all_and_explicit_billing_include_metered() -> None:
    every = evaluate_availability(_mixed(), {}, NOW, include_all=True)
    assert [r.key for r in every.rows][-1] == "d@a/x"
    metered = evaluate_availability(_mixed(), {}, NOW, billing=("metered",))
    assert [r.key for r in metered.rows] == ["d@a/x"]
    with pytest.raises(ValueError, match="unknown billing"):
        evaluate_availability(_mixed(), {}, NOW, billing=("bogus",))


def test_a_broken_overlay_fails_closed_to_raw_pools() -> None:
    pools = [
        _pool("llm:x:7d", left=80, window_left=30),
        _pool("llm:a:5h", left=10, window_left=90, seconds=H5),
    ]
    rep = evaluate_availability(empty_overlay("config", "overlay missing"), pools, NOW)
    assert rep.overlay_error == "overlay missing"
    assert rep.rows == ()
    assert [w.pool_key for w in rep.raw_pools] == ["llm:a:5h", "llm:x:7d"]
    assert rep.raw_pools[0].advice == av.USE_SPARINGLY


def test_the_seed_overlay_evaluates_with_no_pools_at_all() -> None:
    import json

    overlay = parse_overlay_json(json.dumps(default_overlay_payload()))
    rep = evaluate_availability(overlay, {}, NOW)
    assert rep.overlay_error is None
    assert all(r.billing != "metered" for r in rep.rows)
    subs = [r for r in rep.rows if r.billing == "subscription"]
    assert subs and all(r.missing_pools and r.advice is None for r in subs)


def test_naive_now_is_refused() -> None:
    with pytest.raises(ValueError, match="timezone"):
        evaluate_availability(_mixed(), {}, datetime(2026, 1, 1))


@pytest.mark.parametrize(
    ("value", "text"),
    [(0.909, "+0.91"), (-0.6957, "-0.70"), (0.001, "0.00"), (None, "-")],
)
def test_urgency_format(value: float | None, text: str) -> None:
    assert av.fmt_urgency(value) == text


def test_prefixed_codex_account_is_passive_and_negative_age_clamps() -> None:
    codex_b = _pool("llm:codex-b:5h", left=70, window_left=50, seconds=H5, stale=True)
    assert av.probe_mode(codex_b) == "passive"
    w = av.evaluate_window(codex_b, NOW)
    assert w.freshness == "idle"
    assert av.fmt_age(-120.0) == "0s ago"


def test_park_only_gate_pool_is_transparent_until_parked_and_isolates_fable() -> None:
    from precis.budget import quota as budget_quota
    from precis.utils.llm import router as llm_router

    assert (
        budget_quota.window_for_notice(
            "You've hit your Fable limit · resets 5am (UTC)."
        )
        == "fable"
    )
    assert llm_router._NOTICE_POOL["fable"] == "llm:claude-sub:fable"

    fable_gate_open = Pool(
        provider="llm:claude-sub:fable",
        capacity=1,
        refill_per_sec=1.0,
        tokens=1.0,
        daily_cap=None,
        cls="llm-api",
        unit=None,
        limit_reported=None,
        used_reported=None,
        remaining_reported=None,
        reported_at=None,
        source=None,
        confidence=None,
        reset_rule=None,
        resets_at=None,
        expires_at=None,
        parked_until=None,
        stale=False,
    )
    fable_gate_parked = dataclasses.replace(
        fable_gate_open, parked_until=NOW + timedelta(hours=2)
    )
    p5 = _pool("llm:claude-sub:5h", left=80, window_left=40, seconds=H5)
    p7 = _pool("llm:claude-sub:7d", left=80, window_left=30)
    ov = DisplayOverlay(
        version=1,
        offerings=(
            OfferingOverlay(
                key="claude-fable-5-2@claude_p/claude-sub",
                label="Fable",
                provider="claude",
                model="claude-fable-5-2",
                effort=None,
                cleverness_rank=1,
                billing="subscription",
                pools=(
                    "llm:claude-sub:fable",
                    "llm:claude-sub:5h",
                    "llm:claude-sub:7d",
                ),
                run="claude -p --model fable",
            ),
            OfferingOverlay(
                key="claude-opus-5-5@claude_p/claude-sub",
                label="Opus",
                provider="claude",
                model="claude-opus-5-5",
                effort=None,
                cleverness_rank=2,
                billing="subscription",
                pools=("llm:claude-sub:5h", "llm:claude-sub:7d"),
                run="claude -p --model opus",
            ),
        ),
        source="test",
    )
    # Unparked: Fable inherits fresh 5h/7d urgency cleanly.
    rep_open = evaluate_availability(ov, [fable_gate_open, p5, p7], NOW)
    fable_r, opus_r = rep_open.rows
    assert fable_r.admission == "open"
    assert fable_r.advice == av.USE_QUICKLY
    assert fable_r.binding_pool == "llm:claude-sub:7d"
    assert fable_r.run == "claude -p --model fable"
    assert opus_r.admission == "open" and opus_r.advice == av.USE_QUICKLY

    # Parked: Fable is throttled with its retry_at; Opus stays open!
    rep_parked = evaluate_availability(ov, [fable_gate_parked, p5, p7], NOW)
    fable_p, opus_p = rep_parked.rows
    assert fable_p.admission == "throttled"
    assert fable_p.binding_pool == "llm:claude-sub:fable"
    assert fable_p.blocking_retry_at == NOW + timedelta(hours=2)
    assert fable_p.advice is None
    assert opus_p.admission == "open" and opus_p.advice == av.USE_QUICKLY


def test_local_serving_status_joins_serving_metrics() -> None:
    from precis.load.serving import ServingRow

    ov = DisplayOverlay(
        version=1,
        offerings=(
            OfferingOverlay(
                key="local-model@local/local",
                label="Local (serving)",
                provider="local",
                model="local-model",
                effort=None,
                cleverness_rank=1,
                billing="local",
                pools=(),
                host="gpu-node-1",
                run="sglang-ask",
            ),
        ),
        source="test",
    )
    live = {"gpu-node-1": ServingRow("gpu-node-1", 1.0, 2.0, 0.12, 15.0, False)}
    rep = evaluate_availability(ov, {}, NOW, serving=live)
    assert rep.rows[0].status_token == "local · gpu-node-1 1r/2q 12%kv"
    stale = {"gpu-node-1": ServingRow("gpu-node-1", 0.0, 0.0, 0.0, 400.0, True)}
    rep_stale = evaluate_availability(ov, {}, NOW, serving=stale)
    assert rep_stale.rows[0].status_token == "local · gpu-node-1 stale"
    assert rep.rows[0].binding_urgency == pytest.approx(av.NO_COST_URGENCY)
    assert rep_stale.rows[0].binding_urgency is None


def test_unstarted_full_5h_defers_to_weekly_and_idle_5h_defers_to_monthly() -> None:
    # AGY 3P: unstarted 100% 5h (resets_at=None) must not hide 3pweekly.
    agy_5h = _pool("llm:agy:3p5h", left=100, window_left=None, seconds=H5)
    agy_wk = _pool("llm:agy:3pweekly", left=86, window_left=81, seconds=WEEK)
    agy_o = _offering("opus@agy/agy", ("llm:agy:3p5h", "llm:agy:3pweekly"))
    (agy_row,) = evaluate_availability(_overlay(agy_o), [agy_5h, agy_wk], NOW).rows
    assert agy_row.binding_pool == "llm:agy:3pweekly"
    assert agy_row.binding_credits_pct == pytest.approx(86.0)
    assert agy_row.advice == av.ON_PACE

    # Kimi: idle 100% 5h (+0.13) must not hide monthly 68% (+0.72 use quickly).
    kimi_5h = _pool("llm:kimi:5h", left=100, window_left=85, seconds=H5)
    kimi_mo = _pool("llm:kimi:monthly", left=68, window_left=29, seconds=2_592_000)
    kimi_o = _offering("kimi@kimi_tree/kimi", ("llm:kimi:5h", "llm:kimi:monthly"))
    (kimi_row,) = evaluate_availability(_overlay(kimi_o), [kimi_5h, kimi_mo], NOW).rows
    assert kimi_row.binding_pool == "llm:kimi:monthly"
    assert kimi_row.binding_credits_pct == pytest.approx(68.0)
    assert kimi_row.advice == av.USE_QUICKLY

    # Free offerings carry mild positive urgency; metered offerings stay None.
    free_o = _offering("swe@devin_tree/devin", (), billing="free", cleverness_rank=1)
    paid_o = _offering(
        "fable@devin_tree/devin", (), billing="metered", cleverness_rank=2
    )
    free_row, paid_row = evaluate_availability(
        _overlay(free_o, paid_o), {}, NOW, include_all=True
    ).rows
    assert free_row.binding_urgency == pytest.approx(av.NO_COST_URGENCY)
    assert paid_row.binding_urgency is None


def test_sort_modes_group_filter_and_exclude_vendor() -> None:
    from precis.load.overlay import BenchmarkScore

    o_astra = _offering(
        "astra@codex/codex",
        ("llm:codex:weekly",),
        cleverness_rank=1,
        group="plan",
        vendor_class="openai",
        coding=BenchmarkScore(68.2, "terminal-bench"),
        reasoning=BenchmarkScore(66.9, "hle-diamond"),
    )
    o_neon = _offering(
        "neon@agy/agy",
        ("llm:agy:geminiweekly",),
        cleverness_rank=2,
        group="plan",
        vendor_class="google",
        coding=BenchmarkScore(61.2, "terminal-bench"),
        reasoning=BenchmarkScore(65.3, "hle-diamond"),
    )
    o_carbon = _offering(
        "carbon@agy/agy",
        ("llm:agy:geminiweekly",),
        cleverness_rank=3,
        group="exec",
        vendor_class="google",
        coding=BenchmarkScore(64.5, "terminal-bench"),
    )
    o_kimi = _offering(
        "kimi@kimi/kimi",
        ("llm:kimi:monthly",),
        cleverness_rank=4,
        group="code",
        vendor_class="moonshot",
        reasoning=BenchmarkScore(29.5, "hle-diamond"),
    )
    ov = _overlay(o_astra, o_neon, o_carbon, o_kimi)
    pools = [
        _pool("llm:codex:weekly", left=41, window_left=44),  # -0.04
        _pool("llm:agy:geminiweekly", left=97, window_left=72),  # +0.26
        _pool("llm:kimi:monthly", left=68, window_left=29, seconds=2_592_000),  # +0.73
    ]

    # pick: plan group first (neon +0.26 beats astra -0.04), then exec, then code
    pick = evaluate_availability(ov, pools, NOW, sort="pick")
    assert [r.key for r in pick.rows] == [
        "neon@agy/agy",
        "astra@codex/codex",
        "carbon@agy/agy",
        "kimi@kimi/kimi",
    ]

    # urgency: highest urgency across all groups
    urg = evaluate_availability(ov, pools, NOW, sort="urgency")
    assert [r.key for r in urg.rows] == [
        "kimi@kimi/kimi",
        "neon@agy/agy",
        "carbon@agy/agy",
        "astra@codex/codex",
    ]

    # coding: highest TB 4.1 score first, unscored last
    coding = evaluate_availability(ov, pools, NOW, sort="coding")
    assert [r.key for r in coding.rows] == [
        "astra@codex/codex",
        "carbon@agy/agy",
        "neon@agy/agy",
        "kimi@kimi/kimi",
    ]

    # reasoning: highest HLE-Diamond first, unscored last
    reas = evaluate_availability(ov, pools, NOW, sort="reasoning")
    assert [r.key for r in reas.rows] == [
        "astra@codex/codex",
        "neon@agy/agy",
        "kimi@kimi/kimi",
        "carbon@agy/agy",
    ]

    # cross-vendor reviewer for a plan-tier OpenAI run: exclude openai, keep plan
    rev = evaluate_availability(
        ov, pools, NOW, groups=("plan",), exclude_vendors=("openai",), sort="pick"
    )
    assert [r.key for r in rev.rows] == ["neon@agy/agy"]

    with pytest.raises(ValueError, match="unknown sort"):
        evaluate_availability(ov, pools, NOW, sort="bogus")
    with pytest.raises(ValueError, match="unknown group"):
        evaluate_availability(ov, pools, NOW, groups=("bogus",))


def test_never_reported_shorter_or_equal_sibling_defers_to_fresh_primary() -> None:
    """Plans that never emit 5h (Codex Pro, Claude Max) still score on their
    fresh weekly window, while never-reported longer windows and stale shorter
    windows continue to suppress optimistic advice."""
    unprobed_5h = _pool(
        "llm:codex:5h", left=None, window_left=None, seconds=H5, stale=True
    )
    fresh_wk = _pool("llm:codex:weekly", left=83, window_left=40, seconds=WEEK)
    codex_o = _offering("astra@codex/codex", ("llm:codex:5h", "llm:codex:weekly"))
    (codex_row,) = evaluate_availability(
        _overlay(codex_o), [unprobed_5h, fresh_wk], NOW
    ).rows
    assert codex_row.admission == "open"
    assert codex_row.binding_pool == "llm:codex:weekly"
    assert codex_row.binding_credits_pct == pytest.approx(83.0)
    assert codex_row.binding_urgency is not None and codex_row.binding_urgency > 0
    assert codex_row.advice == av.USE_QUICKLY

    # Reverse: fresh 5h beside a NEVER-REPORTED longer weekly window still blocks
    # optimistic advice because the longer budget is unknown.
    fresh_5h = _pool("llm:x:5h", left=90, window_left=40, seconds=H5)
    unprobed_wk = _pool(
        "llm:x:7d", left=None, window_left=None, seconds=WEEK, stale=True
    )
    x_o = _offering("m@a/x", ("llm:x:5h", "llm:x:7d"))
    (x_row,) = evaluate_availability(_overlay(x_o), [fresh_5h, unprobed_wk], NOW).rows
    assert x_row.binding_pool == "llm:x:7d"
    assert x_row.binding_urgency is None and x_row.advice is None


def test_equal_cadence_tie_breaker_picks_tighter_fable_over_general_7d() -> None:
    """When both llm:claude-sub:fable (7d) and llm:claude-sub:7d (7d) are fresh,
    the tighter (lower-urgency) sibling binds Fable."""
    unprobed_5h = _pool(
        "llm:claude-sub:5h", left=None, window_left=None, seconds=H5, stale=True
    )
    gen_7d = _pool("llm:claude-sub:7d", left=66, window_left=30, seconds=WEEK)
    tight_fable = _pool("llm:claude-sub:fable", left=10, window_left=30, seconds=WEEK)
    loose_fable = _pool("llm:claude-sub:fable", left=80, window_left=30, seconds=WEEK)
    fable_o = _offering(
        "fable@claude/claude-sub",
        ("llm:claude-sub:fable", "llm:claude-sub:5h", "llm:claude-sub:7d"),
    )

    # Tighter Fable (10% left) binds over general 7d (66% left).
    (row_tight,) = evaluate_availability(
        _overlay(fable_o), [tight_fable, unprobed_5h, gen_7d], NOW
    ).rows
    assert row_tight.binding_pool == "llm:claude-sub:fable"
    assert row_tight.binding_credits_pct == pytest.approx(10.0)
    assert row_tight.advice == av.USE_SPARINGLY

    # When general 7d (66% left) is tighter than Fable (80% left), general 7d binds.
    (row_loose,) = evaluate_availability(
        _overlay(fable_o), [loose_fable, unprobed_5h, gen_7d], NOW
    ).rows
    assert row_loose.binding_pool == "llm:claude-sub:7d"
    assert row_loose.binding_credits_pct == pytest.approx(66.0)
    assert row_loose.advice == av.USE_QUICKLY
