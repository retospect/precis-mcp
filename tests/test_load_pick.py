"""The chain-step offering picker: class floors, filters, holds and retry times."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import precis.load.availability as pick_mod
from precis.load.overlay import DisplayOverlay, OfferingOverlay
from precis.load.pick import Pick, Wait, pick_offering
from precis.utils.llm.accounts import Pool

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
CLASSES = ("code", "exec", "plan")
PROVIDERS = ("codex", "claude", "agy", "kimi", "devin", "local")
WEEK = 604_800


def _pool(
    key: str,
    *,
    left: float,
    reset_in: timedelta,
    parked_in: timedelta | None = None,
) -> Pool:
    """A reported percent pool ending ``reset_in`` after ``NOW``."""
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
        reset_rule=f"rolling:{WEEK}",
        resets_at=NOW + reset_in,
        expires_at=None,
        parked_until=NOW + parked_in if parked_in is not None else None,
        stale=False,
    )


def _offering(
    name: str,
    group: str,
    *,
    provider: str = "codex",
    vendor: str | None = "openai",
    pools: Sequence[str] = (),
    rank: int = 1,
    effort: str | None = None,
) -> OfferingOverlay:
    """One small overlay offering with a canonical-looking key."""
    return OfferingOverlay(
        key=f"{name}@test/{provider}",
        label=name,
        provider=provider,
        model=name,
        effort=effort,
        cleverness_rank=rank,
        billing="subscription" if pools else "local",
        pools=tuple(pools),
        vendor_class=vendor,
        group=group,
    )


def _overlay(*offerings: OfferingOverlay) -> DisplayOverlay:
    return DisplayOverlay(version=1, offerings=offerings, source="test")


def _choose(
    overlay: DisplayOverlay,
    pools: Mapping[str, Pool] | Sequence[Pool] = (),
    *,
    floor: int = 0,
    **kw: Any,
) -> Pick | Wait:
    args: dict[str, Any] = {"classes": CLASSES, "providers": PROVIDERS}
    args.update(kw)
    return pick_offering(overlay, pools, NOW, floor=floor, **args)


@pytest.mark.parametrize(
    ("floor", "key", "group"),
    [
        (0, "code-model@test/kimi", "code"),
        (1, "exec-model@test/agy", "exec"),
        (2, "plan-model@test/claude", "plan"),
    ],
)
def test_the_floor_is_the_lowest_class_considered(
    floor: int, key: str, group: str
) -> None:
    overlay = _overlay(
        _offering("code-model", "code", provider="kimi", vendor="moonshot"),
        _offering("exec-model", "exec", provider="agy", vendor="google", effort="high"),
        _offering("plan-model", "plan", provider="claude", vendor="claude"),
    )
    got = _choose(overlay, floor=floor)
    assert isinstance(got, Pick)
    assert (got.key, got.group) == (key, group)


def test_a_lower_open_class_is_never_picked_below_the_floor() -> None:
    overlay = _overlay(
        _offering("code-model", "code", provider="kimi", vendor="moonshot"),
        _offering(
            "exec-model",
            "exec",
            provider="agy",
            vendor="google",
            pools=("llm:exec:weekly",),
        ),
        _offering(
            "plan-model",
            "plan",
            provider="claude",
            vendor="claude",
            pools=("llm:plan:weekly",),
        ),
    )
    pools = [
        _pool("llm:exec:weekly", left=0, reset_in=timedelta(minutes=10)),
        _pool("llm:plan:weekly", left=0, reset_in=timedelta(minutes=10)),
    ]
    assert isinstance(_choose(overlay, pools, floor=1), Wait)


def test_a_closed_class_falls_through_to_the_next_class() -> None:
    overlay = _overlay(
        _offering(
            "code-model",
            "code",
            provider="kimi",
            vendor="moonshot",
            pools=("llm:code:weekly",),
        ),
        _offering("exec-model", "exec", provider="agy", vendor="google"),
    )
    pools = [_pool("llm:code:weekly", left=0, reset_in=timedelta(minutes=10))]
    got = _choose(overlay, pools)
    assert isinstance(got, Pick)
    assert (got.key, got.group) == ("exec-model@test/agy", "exec")


@pytest.mark.parametrize(
    ("work_class", "picked"),
    [("deliverable", True), ("interactive", True), ("background", False)],
)
def test_held_background_admits_deliverable_and_interactive_only(
    work_class: str, picked: bool
) -> None:
    overlay = _overlay(
        _offering(
            "held-model",
            "code",
            provider="kimi",
            vendor="moonshot",
            pools=("llm:held:weekly",),
        )
    )
    pools = [_pool("llm:held:weekly", left=5, reset_in=timedelta(hours=8))]
    got = _choose(overlay, pools, work_class=work_class)
    assert isinstance(got, Pick) is picked


def test_exclude_vendors_removes_every_provider_of_that_vendor_class() -> None:
    overlay = _overlay(
        _offering("direct-claude", "code", provider="claude", vendor="claude", rank=1),
        _offering("indy-claude", "code", provider="agy", vendor="Claude", rank=2),
        _offering("google-model", "code", provider="agy", vendor="google", rank=3),
    )
    got = _choose(overlay, exclude_vendors=("claude",))
    assert isinstance(got, Pick)
    assert got.key == "google-model@test/agy"


def test_only_vendor_matches_without_regard_to_case_and_is_lowered() -> None:
    overlay = _overlay(
        _offering("google-model", "code", provider="agy", vendor="google", rank=1),
        _offering("openai-model", "code", provider="codex", vendor="OpenAI", rank=2),
    )
    got = _choose(overlay, only_vendor="oPeNaI")
    assert got == Pick(
        key="openai-model@test/codex",
        provider="codex",
        model="openai-model",
        effort=None,
        vendor="openai",
        group="code",
    )


def test_providers_filter_never_returns_another_program_family() -> None:
    overlay = _overlay(
        _offering("claude-model", "code", provider="claude", vendor="claude", rank=1),
        _offering("codex-model", "code", provider="codex", vendor="openai", rank=2),
    )
    got = _choose(overlay, providers=("codex",))
    assert isinstance(got, Pick)
    assert got.provider == "codex"


FUTURE_ASIDE = (NOW + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
NAIVE_FUTURE_ASIDE = (NOW + timedelta(minutes=5)).replace(tzinfo=None).isoformat()
PAST_ASIDE = (NOW - timedelta(minutes=5)).isoformat()


@pytest.mark.parametrize(
    ("aside_text", "expected"),
    [
        (FUTURE_ASIDE, "second-model@test/codex"),
        (NAIVE_FUTURE_ASIDE, "second-model@test/codex"),
        (PAST_ASIDE, "first-model@test/codex"),
        ("not-a-time", "first-model@test/codex"),
        ("", "first-model@test/codex"),
    ],
)
def test_set_aside_skips_a_key_only_until_its_time(
    aside_text: str, expected: str
) -> None:
    overlay = _overlay(
        _offering("first-model", "code", rank=1),
        _offering("second-model", "code", rank=2),
    )
    got = _choose(overlay, set_aside={"first-model@test/codex": aside_text})
    assert isinstance(got, Pick)
    assert got.key == expected


@pytest.mark.parametrize(
    ("reset_in", "wait_for"),
    [
        (timedelta(minutes=5), timedelta(minutes=5)),
        (timedelta(seconds=10), timedelta(seconds=60)),
        (timedelta(hours=3), timedelta(minutes=15)),
    ],
)
def test_wait_uses_the_reset_clamped_to_one_to_fifteen_minutes(
    reset_in: timedelta, wait_for: timedelta
) -> None:
    overlay = _overlay(
        _offering(
            "dry-model",
            "code",
            pools=("llm:dry:weekly",),
        )
    )
    pools = [_pool("llm:dry:weekly", left=0, reset_in=reset_in)]
    got = _choose(overlay, pools)
    assert isinstance(got, Wait)
    assert got.until == NOW + wait_for


def test_wait_uses_the_earliest_blocking_time() -> None:
    overlay = _overlay(_offering("parked-model", "code", pools=("llm:parked:weekly",)))
    pools = [
        _pool(
            "llm:parked:weekly",
            left=80,
            reset_in=timedelta(minutes=10),
            parked_in=timedelta(minutes=4),
        )
    ]
    got = _choose(overlay, pools)
    assert isinstance(got, Wait)
    assert got.until == NOW + timedelta(minutes=4)


def test_wait_uses_the_earliest_set_aside_time() -> None:
    overlay = _overlay(
        _offering("first-model", "code", rank=1),
        _offering("second-model", "code", rank=2),
    )
    got = _choose(
        overlay,
        set_aside={
            "first-model@test/codex": (NOW + timedelta(minutes=7)).isoformat(),
            "second-model@test/codex": (NOW + timedelta(minutes=9)).isoformat(),
        },
    )
    assert isinstance(got, Wait)
    assert got.until == NOW + timedelta(minutes=7)


def test_without_a_known_recovery_time_wait_is_fifteen_minutes() -> None:
    overlay = _overlay(_offering("claude-model", "code", provider="claude"))
    got = _choose(overlay, providers=("codex",))
    assert got == Wait(NOW + timedelta(minutes=15))


def test_missing_pool_rows_leave_an_offering_open() -> None:
    overlay = _overlay(
        _offering("missing-pool-model", "code", pools=("llm:missing:weekly",))
    )
    got = _choose(overlay, {})
    assert isinstance(got, Pick)
    assert got.key == "missing-pool-model@test/codex"


def test_an_overlay_without_offerings_waits() -> None:
    assert isinstance(_choose(_overlay()), Wait)


def test_every_class_gets_its_own_availability_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []
    real = pick_mod.evaluate_availability

    def spy(
        overlay: DisplayOverlay,
        pools: Mapping[str, Pool] | Sequence[Pool],
        now: datetime,
        **kw: Any,
    ) -> Any:
        calls.append(kw["groups"])
        return real(overlay, pools, now, **kw)

    monkeypatch.setattr(pick_mod, "evaluate_availability", spy)
    overlay = _overlay(
        _offering("code-model", "code", pools=("llm:code:weekly",)),
        _offering("exec-model", "exec"),
    )
    pools = [_pool("llm:code:weekly", left=0, reset_in=timedelta(minutes=10))]
    assert isinstance(_choose(overlay, pools), Pick)
    assert calls == [("code",), ("exec",)]


@pytest.mark.parametrize("floor", [-1, 3])
def test_a_floor_outside_the_classes_is_refused(floor: int) -> None:
    with pytest.raises(ValueError, match="floor"):
        _choose(_overlay(), floor=floor)


def test_an_unknown_work_class_is_refused() -> None:
    with pytest.raises(ValueError, match="work class"):
        _choose(_overlay(), work_class="cheap")


def test_a_naive_now_is_refused() -> None:
    with pytest.raises(ValueError, match="timezone"):
        pick_offering(
            _overlay(),
            {},
            datetime(2026, 12, 20, 12, 0),
            classes=CLASSES,
            providers=PROVIDERS,
        )
