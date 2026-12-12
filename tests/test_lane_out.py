"""gr8888343 part 1: one "lane out until T" fact for every reader.

On 9 Dec 2026 the codex account ran out of quota; the pool ledger parked
``llm:codex:weekly`` but the slice pickers read only
``llm_account.parked_reason``, so every new review still went to codex,
failed in a second and parked for two hours. :mod:`precis.utils.llm.lane_out`
now joins both parks: the pickers (through ``Lane.parked``), the router's
gate (pool pacing and the account's lane park) and the ``/accounts`` and
``/pools`` views read it, and a pool park ends by itself at ``T``.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from precis.plans import boundary, lanes
from precis.utils.llm import accounts, decide, lane_out
from precis.utils.llm.policy import Requirement
from precis.utils.llm.router import Tier
from tests._lane_rows import seed_lane, use_lanes

POOL = "llm:codex:weekly"
NOW = datetime(2026, 12, 9, 14, 40, tzinfo=UTC)


def _pool(until: datetime | None, source: str = "provider") -> Any:
    return SimpleNamespace(provider=POOL, parked_until=until, source=source)


def _review_lanes(
    monkeypatch: pytest.MonkeyPatch, until: datetime | None
) -> tuple[lanes.Lane, ...]:
    """codex (openai, review) and claude-sub (anthropic, every class), the
    codex account naming its weekly pool, that pool parked until ``until``."""
    use_lanes(
        monkeypatch,
        seed_lane("codex"),
        seed_lane("claude-sub"),
        pools={"codex": (POOL,)},
        pool_rows=(_pool(until),),
    )
    return lanes.load_lanes(object())


# ── the fact itself ─────────────────────────────────────────────────────


def test_pool_park_is_out_until_t_and_ends_by_itself() -> None:
    now = datetime(2026, 12, 9, 14, 40, tzinfo=UTC)
    t = datetime(2026, 12, 10, 7, 31, tzinfo=UTC)
    account = SimpleNamespace(pools=(POOL, "llm:codex:other"), parked_reason=None)
    pools = {POOL: _pool(t), "llm:codex:other": _pool(now + timedelta(hours=1))}
    out = lane_out.account_out(account, pools, now)
    assert out is not None and out.until == t and out.source == f"pool:{POOL}"
    assert not out.open_ended
    assert out.describe().startswith("out until 2026-12-10T07:31Z")
    assert lane_out.account_out(account, pools, t) is None  # ends at T
    assert lane_out.pool_out_until(pools[POOL], t - timedelta(seconds=1)) == t
    assert lane_out.pool_out_until(pools[POOL], t) is None


def test_a_non_utc_park_reads_and_prints_in_utc() -> None:
    """gr8888343 review S7: a tz-aware ``parked_until`` in another zone is
    converted, so the literal ``Z`` the views print is true."""
    from datetime import timezone

    plus_one = timezone(timedelta(hours=1))
    now = datetime(2026, 12, 9, 14, 40, tzinfo=UTC)
    local = datetime(2026, 12, 10, 8, 31, tzinfo=plus_one)
    account = SimpleNamespace(pools=(POOL,), parked_reason=None)
    out = lane_out.account_out(account, {POOL: _pool(local)}, now)
    assert out is not None and out.until.utcoffset() == timedelta(0)
    assert out.describe().startswith("out until 2026-12-10T07:31Z")


def test_lane_park_is_open_ended_and_wins() -> None:
    now = datetime(2026, 12, 9, tzinfo=UTC)
    account = SimpleNamespace(pools=(POOL,), parked_reason="auth:not-logged-in")
    out = lane_out.account_out(account, {POOL: _pool(now + timedelta(hours=1))}, now)
    assert out is not None and out.open_ended and out.why == "auth:not-logged-in"
    assert lane_out.lane_out_until(seed_lane("codex"), now) is None


def test_derived_lane_carries_the_pool_park(monkeypatch: pytest.MonkeyPatch) -> None:
    t = datetime.now(UTC) + timedelta(hours=16)
    table = _review_lanes(monkeypatch, t)
    codex = next(ln for ln in table if ln.name == "codex")
    assert codex.parked and codex.enabled
    assert lane_out.lane_out_until(codex) == t
    assert codex.parked_reason is None  # the lane park column stays untouched
    after = t + timedelta(seconds=1)
    assert lane_out.lane_out(codex, after) is None


# ── every picker ────────────────────────────────────────────────────────


@pytest.mark.parametrize("task_class", ["review", "validate"])
def test_pickers_skip_a_pool_parked_lane_until_t(
    monkeypatch: pytest.MonkeyPatch, task_class: str
) -> None:
    """``pick_lane`` and ``boundary.pick_lane`` never return codex while
    its pool is parked, and do once the park has ended."""
    table = _review_lanes(monkeypatch, datetime.now(UTC) + timedelta(hours=16))
    for pick in (lanes.pick_lane, boundary.pick_lane):
        got = pick(object(), task_class, lanes=table, counts={})
        assert got is not None and got.name == "claude-sub", pick
        # The review rule's exclusion cannot pull the parked lane back in.
        got = pick(
            object(), task_class, lanes=table, counts={}, exclude_vendor="anthropic"
        )
        assert got is not None and got.name == "claude-sub", pick
    only_codex = tuple(ln for ln in table if ln.name == "codex")
    assert lanes.pick_lane(object(), task_class, lanes=only_codex, counts={}) is None

    table = _review_lanes(monkeypatch, datetime.now(UTC) - timedelta(seconds=1))
    got = lanes.pick_lane(
        object(), task_class, lanes=table, counts={}, exclude_vendor="anthropic"
    )
    assert got is not None and got.name == "codex"


def test_outage_alternative_does_not_count_a_pool_parked_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``run_slice._outage_alternative`` reads the same fact: with codex
    out, a claude-sub outage on a build has no other vendor to switch to."""
    from precis.workers.job_types import run_slice

    table = _review_lanes(monkeypatch, datetime.now(UTC) + timedelta(hours=1))
    table = tuple(
        replace(ln, task_classes=frozenset({"code", "review"}))
        if ln.name == "codex"
        else ln
        for ln in table
    )
    todo = SimpleNamespace(meta={"task_class": "code"})
    monkeypatch.setattr(run_slice, "_todo_ref", lambda store, todo_id: todo)
    monkeypatch.setattr(run_slice, "_todo_pins_lane", lambda store, todo_id: False)
    monkeypatch.setattr(lanes, "live_lane_counts", lambda store: {})
    monkeypatch.setattr(lanes, "lane_backoffs", lambda store, now=None: {})
    assert not run_slice._outage_alternative(object(), 42, {}, "anthropic", table)
    open_codex = tuple(replace(ln, pool_out=None) for ln in table)
    assert run_slice._outage_alternative(object(), 42, {}, "anthropic", open_codex)


# ── the router's gate ───────────────────────────────────────────────────


def _codex_offering() -> decide.Offering:
    return decide.Offering(
        key="codex:gpt",
        model="gpt-x",
        provider="openai",
        account="codex",
        adapter="codex_exec",
        billing="subscription",
        pool_keys=(POOL,),
        capability={"task:*": 1},
        tier_floor=Tier.SMALL.value,
    )


def _ledger(account: accounts.Account, until: datetime | None) -> decide.Ledger:
    now = NOW
    pool = accounts.Pool(
        provider=POOL,
        capacity=1,
        refill_per_sec=1.0,
        tokens=1,
        daily_cap=None,
        cls="llm-api",
        unit="percent",
        limit_reported=None,
        used_reported=None,
        remaining_reported=None,
        reported_at=None,
        source="provider",
        confidence=None,
        reset_rule=None,
        resets_at=None,
        expires_at=None,
        parked_until=until,
        stale=True,
    )
    return decide.Ledger(
        (_codex_offering(),),
        {"codex": account},
        {POOL: accounts.pacing(pool, now)},
        frozenset(),
        now,
    )


def _account(monkeypatch: pytest.MonkeyPatch, **kw: Any) -> accounts.Account:
    codex = replace(seed_lane("codex"), **kw)
    use_lanes(monkeypatch, codex, pools={"codex": (POOL,)})
    no_db: Any = object()
    (row,) = accounts.list_accounts(no_db)
    return row


def test_router_refuses_a_pool_parked_account_until_t(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account(monkeypatch)
    req = decide.SliceRequest("review")
    r = Requirement(tier_floor=Tier.SMALL)
    o = _codex_offering()
    parked = _ledger(account, NOW + timedelta(hours=16))
    assert decide._rejection(o, req, r, parked) == ("availability", "pool exhausted")
    ended = _ledger(account, NOW - timedelta(seconds=1))
    assert decide._rejection(o, req, r, ended) is None


def test_router_refuses_a_lane_parked_account(monkeypatch: pytest.MonkeyPatch) -> None:
    account = _account(monkeypatch, parked_reason="auth:http-401")
    ledger = _ledger(account, None)
    got = decide._rejection(
        _codex_offering(),
        decide.SliceRequest("review"),
        Requirement(tier_floor=Tier.SMALL),
        ledger,
    )
    assert got == ("availability", "account lane parked (auth:http-401)")


# ── the views (real DB) ─────────────────────────────────────────────────


@pytest.fixture
def _codex_pool_parked(store: Any) -> Iterator[datetime]:
    with store.pool.connection() as conn:
        before = conn.execute(
            "SELECT parked_until, source FROM external_rate_limits WHERE provider = %s",
            (POOL,),
        ).fetchone()
    assert before is not None, "the seeded codex weekly pool row"
    t = datetime(2099, 12, 10, 7, 31, tzinfo=UTC)
    assert accounts.record_pool_failure(
        store, POOL, reason_class="quota", retry_at=t, notice="provider"
    )
    yield t
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE external_rate_limits SET parked_until = %s, source = %s "
            "WHERE provider = %s",
            (*before, POOL),
        )


def test_lane_table_and_views_show_out_until_t(
    store: Any, _codex_pool_parked: datetime
) -> None:
    from precis.dispatch import Hub
    from precis.handlers.llm import LlmHandler

    t = _codex_pool_parked
    codex = lanes.get_lane("codex", store)
    assert codex is not None and codex.parked and lane_out.lane_out_until(codex) == t
    pick = lanes.pick_lane(store, "review", lanes=(codex,), counts={})
    assert pick is None
    handler = LlmHandler(hub=Hub(store=store))
    line = next(
        ln
        for ln in handler.get(id="/accounts").body.splitlines()
        if ln.strip().startswith("codex:")
    )
    assert "out_until=2099-12-10T07:31:00Z" in line and POOL in line
    pool_line = next(
        ln
        for ln in handler.get(id="/pools").body.splitlines()
        if ln.strip().startswith(POOL)
    )
    assert "retry_at=2099-12-10T07:31:00Z" in pool_line
    assert "pacing=exhausted" in pool_line
