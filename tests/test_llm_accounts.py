"""Tests for the llm_account / pool ledger reader (migration 0280, S1a).

Covers: the five seeded accounts and the seeded pools read back correctly
(acceptance a), including 0387's Codex 5h and observation-only agy pools; the
strict report writer; the reset-rule grammar round-trips and refuses garbage
(acceptance d); ``next_reset`` is correct for rolling and calendar rules,
including across a UTC/local day boundary (acceptance d); ``window_left_pct``.
Real PG.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from psycopg import sql

from precis.utils.llm.accounts import (
    CalendarReset,
    ExpiresReset,
    Pool,
    RollingReset,
    format_reset_rule,
    get_account,
    list_accounts,
    list_pools,
    next_reset,
    parse_reset_rule,
    record_pool_failure,
    record_pool_report,
    window_left_pct,
)

AGY_POOLS = (
    "llm:agy:geminiweekly",
    "llm:agy:gemini5h",
    "llm:agy:3pweekly",
    "llm:agy:3p5h",
)
SEEDED_POOLS = (
    "llm:claude-sub:5h",
    "llm:claude-sub:7d",
    "llm:claude-sub:fable",
    "llm:codex:5h",
    "llm:codex:weekly",
    "llm:kimi:5h",
    "llm:kimi:monthly",
    "llm:devin:sessions",
    "llm:devin:acu",
    "llm:openrouter:credits",
    *AGY_POOLS,
)


@pytest.fixture
def restore_seeded_pools(store: Any) -> Iterator[None]:
    """Preserved tables must be restored even when randomly ordered."""
    with store.pool.connection() as conn:
        cursor = conn.execute(
            "SELECT * FROM external_rate_limits WHERE provider = ANY(%s)",
            (list(SEEDED_POOLS),),
        )
        rows = cursor.fetchall()
        assert cursor.description is not None
        columns = [column.name for column in cursor.description]
    try:
        yield
    finally:
        assignments = sql.SQL(", ").join(
            sql.SQL("{} = %s").format(sql.Identifier(column)) for column in columns
        )
        statement = sql.SQL(
            "UPDATE external_rate_limits SET {} WHERE provider = %s"
        ).format(assignments)
        key_index = columns.index("provider")
        with store.pool.connection() as conn:
            for row in rows:
                conn.execute(statement, (*row, row[key_index]))


@pytest.mark.usefixtures("restore_seeded_pools")
class TestPoolReport:
    def test_monotone_guard(self, store: Any) -> None:
        now = datetime.now(UTC)
        key = "llm:claude-sub:5h"
        assert record_pool_report(
            store,
            key,
            used=55,
            remaining=45,
            limit=100,
            source="provider",
            reported_at=now,
        )
        assert not record_pool_report(
            store,
            key,
            used=12,
            source="estimate",
            reported_at=now - timedelta(seconds=1),
        )
        pool = next(p for p in list_pools(store) if p.provider == key)
        assert pool.used_reported == 55
        assert pool.remaining_reported == 45
        assert pool.reported_at == now
        assert pool.source == "provider"

    def test_a_report_replaces_the_measurement_whole(self, store: Any) -> None:
        """A newer partial report never stamps its time on an older figure:
        the missing side is the complement, an absent reset clears."""
        key = "llm:claude-sub:5h"
        first = datetime.now(UTC)
        reset = first + timedelta(hours=3)
        assert record_pool_report(
            store,
            key,
            used=55,
            remaining=45,
            limit=100,
            source="provider",
            reported_at=first,
            resets_at=reset,
        )
        second = first + timedelta(seconds=30)
        assert record_pool_report(
            store, key, used=60, source="provider", reported_at=second
        )
        pool = next(p for p in list_pools(store) if p.provider == key)
        assert (pool.used_reported, pool.remaining_reported) == (60, 40)
        assert pool.limit_reported == 100
        assert pool.resets_at is None
        assert pool.reported_at == second
        third = second + timedelta(seconds=30)
        new_reset = reset + timedelta(hours=1)
        assert record_pool_report(
            store,
            key,
            remaining=30,
            source="provider",
            reported_at=third,
            resets_at=new_reset,
        )
        pool = next(p for p in list_pools(store) if p.provider == key)
        assert (pool.used_reported, pool.remaining_reported) == (70, 30)
        assert pool.resets_at == new_reset
        assert pool.reported_at == third

    def test_percent_pool_complement_without_a_stored_limit(self, store: Any) -> None:
        key = "llm:codex:5h"
        now = datetime.now(UTC)
        assert record_pool_report(
            store, key, used=37, source="provider", reported_at=now
        )
        pool = next(p for p in list_pools(store) if p.provider == key)
        assert (pool.used_reported, pool.remaining_reported) == (37, 63)
        assert pool.limit_reported is None

    def test_equal_timestamp_replay_is_ignored(self, store: Any) -> None:
        key = "llm:codex:weekly"
        now = datetime.now(UTC)
        assert record_pool_report(
            store, key, used=10, limit=100, source="provider", reported_at=now
        )
        assert not record_pool_report(
            store, key, used=90, source="estimate", reported_at=now
        )
        pool = next(p for p in list_pools(store) if p.provider == key)
        assert pool.used_reported == 10 and pool.source == "provider"

    @pytest.mark.parametrize(
        "bad",
        [
            {"reported_at": datetime(2026, 12, 9, 12)},
            {"reported_at": "2026-12-09T12:00:00Z"},
            {"reported_at": None},
            {"skew": timedelta(minutes=6)},
            {"resets_at": datetime(2026, 12, 10)},
            {"used": float("nan")},
            {"used": float("inf")},
            {"used": -1},
            {"used": True},
            {"used": "5"},
            {"remaining": float("-inf")},
            {"limit": float("nan")},
            {"used": None, "remaining": None},
        ],
        ids=[
            "naive",
            "string",
            "undated",
            "future-skew",
            "naive-reset",
            "nan",
            "inf",
            "negative",
            "bool",
            "text",
            "remaining-inf",
            "limit-nan",
            "no-figure",
        ],
    )
    def test_invalid_reports_are_refused_without_a_write(
        self, store: Any, bad: dict[str, Any]
    ) -> None:
        key = "llm:codex:weekly"
        now = datetime(2026, 12, 9, 12, tzinfo=UTC)
        before = next(p for p in list_pools(store) if p.provider == key)
        kw: dict[str, Any] = {
            "used": 10,
            "remaining": 90,
            "limit": 100,
            "reported_at": now + bad.pop("skew", timedelta(0)),
        }
        kw.update(bad)
        assert not record_pool_report(store, key, source="provider", now=now, **kw)
        assert next(p for p in list_pools(store) if p.provider == key) == before

    def test_skew_inside_the_margin_is_accepted(self, store: Any) -> None:
        now = datetime.now(UTC)
        assert record_pool_report(
            store,
            "llm:codex:weekly",
            used=1,
            source="provider",
            reported_at=now + timedelta(minutes=4),
            now=now,
        )

    def test_codex_5h_and_weekly_both_persist(self, store: Any) -> None:
        now = datetime.now(UTC)
        for key, used in (("llm:codex:5h", 30), ("llm:codex:weekly", 12)):
            assert record_pool_report(
                store,
                key,
                used=used,
                remaining=100 - used,
                limit=100,
                source="provider",
                reported_at=now,
                resets_at=now + timedelta(hours=2),
            )
        pools = {p.provider: p for p in list_pools(store)}
        assert pools["llm:codex:5h"].used_reported == 30
        assert pools["llm:codex:weekly"].used_reported == 12

    def test_park_only_extends_and_tracks_provenance(self, store: Any) -> None:
        key = "llm:devin:sessions"
        until = datetime.now(UTC) + timedelta(days=1)
        assert record_pool_failure(
            store, key, reason_class="paused", retry_at=until, notice="provider"
        )
        assert record_pool_failure(
            store, key, reason_class="paused", retry_at=until - timedelta(hours=1)
        )
        pool = next(p for p in list_pools(store) if p.provider == key)
        assert pool.parked_until == until
        assert pool.source == "provider"
        later = until + timedelta(hours=1)
        assert record_pool_failure(store, key, reason_class="paused", retry_at=later)
        pool = next(p for p in list_pools(store) if p.provider == key)
        assert pool.parked_until == later
        assert pool.source == "estimate"

    @pytest.mark.parametrize(
        "key", ["llm:missing:weekly", "host:pool-writer-unknown.example"]
    )
    def test_unknown_key_refuses_without_inserting(
        self, store: Any, caplog: pytest.LogCaptureFixture, key: str
    ) -> None:
        now = datetime.now(UTC)
        assert not record_pool_report(store, key, source="provider", reported_at=now)
        assert not record_pool_failure(store, key, reason_class="quota", retry_at=now)
        assert "unknown pool key" in caplog.text
        with store.pool.connection() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM external_rate_limits WHERE provider = %s", (key,)
                ).fetchone()
                is None
            )

    def test_limit_only_fills_null_and_decimal_readback(self, store: Any) -> None:
        now = datetime.now(UTC)
        key = "llm:codex:weekly"
        assert record_pool_report(
            store,
            key,
            used=Decimal("37.25"),
            remaining=Decimal("62.75"),
            limit=100,
            source="provider",
            reported_at=now,
        )
        assert record_pool_report(
            store,
            key,
            used=Decimal("37.25"),
            remaining=Decimal("62.75"),
            limit=200,
            source="provider",
            reported_at=now + timedelta(seconds=1),
        )
        assert record_pool_report(
            store,
            "llm:devin:sessions",
            used=0,
            limit=100,
            source="provider",
            reported_at=now,
        )
        pools = {p.provider: p for p in list_pools(store)}
        assert pools[key].limit_reported == 100
        assert pools[key].used_reported == 37.25
        assert pools[key].remaining_reported == 62.75
        assert pools["llm:devin:sessions"].limit_reported == 1
        assert pools["llm:devin:sessions"].remaining_reported == 1
        assert pools[key].unit == "percent"
        assert pools["llm:claude-sub:5h"].reset_rule == "rolling:18000"
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT used_reported FROM external_rate_limits WHERE provider = %s",
                (key,),
            ).fetchone()
        assert row is not None
        assert row[0] == Decimal("37.25")

    def test_stale_boundary(self, store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        from precis.utils.llm import accounts

        now = datetime(2026, 11, 6, tzinfo=UTC)

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> FixedDatetime:
                return cls(2026, 11, 6, tzinfo=UTC)

        monkeypatch.setattr(accounts, "datetime", FixedDatetime)
        monkeypatch.setattr(accounts.settings, "get_int", lambda *args, **kwargs: 7200)
        keys = ("llm:claude-sub:5h", "llm:claude-sub:7d", "llm:codex:weekly")
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE external_rate_limits SET reported_at = NULL "
                "WHERE provider = ANY(%s)",
                (list(keys),),
            )
        assert record_pool_report(
            store,
            keys[0],
            used=1,
            source="provider",
            reported_at=now - timedelta(seconds=7200),
            now=now,
        )
        assert record_pool_report(
            store,
            keys[1],
            used=1,
            source="provider",
            reported_at=now - timedelta(seconds=7200, microseconds=1),
            now=now,
        )
        pools = {p.provider: p for p in list_pools(store)}
        assert pools[keys[0]].stale is False
        assert pools[keys[1]].stale is True
        assert pools[keys[2]].stale is True


class TestSeededAccounts:
    def test_five_accounts_seeded(self, store: Any) -> None:
        accounts = list_accounts(store)
        names = {a.name for a in accounts}
        assert names == {"claude-sub", "codex", "devin", "kimi", "metered"}

    def test_claude_sub_fields(self, store: Any) -> None:
        a = get_account(store, "claude-sub")
        assert a is not None
        assert a.vendor == "anthropic"
        assert a.plan == "subscription"
        assert a.adapter == "claude_p"
        assert a.concurrency == 2
        assert a.task_classes == ("*",)
        assert tuple(a.models) == (
            "claude-haiku-5-5",
            "claude-sonnet-5-5",
            "claude-opus-5-5",
        )
        assert a.default_model == "claude-sonnet-5-5"
        assert a.enabled is True
        assert a.api_key_ref is None
        assert set(a.pools) == {"llm:claude-sub:5h", "llm:claude-sub:7d"}

    def test_devin_fields_and_entitlement(self, store: Any) -> None:
        a = get_account(store, "devin")
        assert a is not None
        assert a.vendor == "cognition"
        assert a.plan == "free-promo"
        assert a.adapter == "devin_tree"
        # 0283 brings the row to the LANES seed's shape so derivation
        # reproduces it: on, cap 3, the three free SWE-2 tiers only.
        assert a.enabled is True
        assert a.concurrency == 3
        assert a.models == ("swe-2-medium", "swe-2-high", "swe-2-max")
        assert a.api_key_ref == "DEVIN_API_TOKEN"
        assert a.promo_expiry is not None and a.promo_expiry.isoformat() == "2026-11-30"
        assert "source" in a.entitlement
        assert a.pools == ("llm:devin:sessions", "llm:devin:acu")

    def test_codex_has_empty_models_and_no_default(self, store: Any) -> None:
        a = get_account(store, "codex")
        assert a is not None
        assert a.models == ()
        assert a.default_model is None
        assert a.api_key_ref is None
        # 0387: the 5h window first, so a refusal naming no week parks it.
        assert a.pools == ("llm:codex:5h", "llm:codex:weekly")

    def test_codex_account_takes_no_code(self, store: Any) -> None:
        """gr573563 / td573580: codex cannot reach the test gate's docker,
        so the account row keeps it to review/validate — the lane fact is
        the row's ``task_classes``, not a code table. The owner flips
        ``code`` back through the account door once codex can test."""
        a = get_account(store, "codex")
        assert a is not None
        assert a.task_classes == ("review", "validate")

    def test_kimi_and_metered_disabled_with_api_key_ref(self, store: Any) -> None:
        kimi = get_account(store, "kimi")
        assert kimi is not None
        assert kimi.enabled is False
        assert kimi.api_key_ref == "KIMI_CODE_API_KEY"
        assert kimi.pools == ("llm:kimi:5h", "llm:kimi:monthly")

        metered = get_account(store, "metered")
        assert metered is not None
        assert metered.enabled is False
        assert metered.api_key_ref is None
        assert metered.pools == ("llm:openrouter:credits",)

    def test_get_account_missing_is_none(self, store: Any) -> None:
        assert get_account(store, "no-such-account") is None


class TestSeededPools:
    def test_seeded_pools(self, store: Any) -> None:
        pools = {p.provider for p in list_pools(store)}
        assert pools == set(SEEDED_POOLS)

    def test_agy_pools_are_observation_only_percent_windows(self, store: Any) -> None:
        pools = {p.provider: p for p in list_pools(store)}
        rules = {key: pools[key].reset_rule for key in AGY_POOLS}
        assert rules == {
            "llm:agy:geminiweekly": "rolling:604800",
            "llm:agy:gemini5h": "rolling:18000",
            "llm:agy:3pweekly": "rolling:604800",
            "llm:agy:3p5h": "rolling:18000",
        }
        assert all(pools[key].unit == "percent" for key in AGY_POOLS)
        attached = {p for a in list_accounts(store) for p in a.pools}
        assert attached.isdisjoint(AGY_POOLS)

    def test_0387_is_idempotent(self, store: Any) -> None:
        from precis.testing.db import MIGRATIONS_DIR

        sql_text = (MIGRATIONS_DIR / "0387_model_availability_pools.sql").read_text(
            encoding="utf-8"
        )
        before = get_account(store, "codex")
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE llm_account SET pools = ARRAY['llm:codex:weekly', "
                "'llm:codex:extra', 'llm:codex:5h'] WHERE name = 'codex'"
            )
        for _ in range(2):
            with store.pool.connection() as conn:
                conn.execute(sql_text)
        try:
            a = get_account(store, "codex")
            assert a is not None
            assert a.pools == ("llm:codex:5h", "llm:codex:weekly", "llm:codex:extra")
        finally:
            assert before is not None
            with store.pool.connection() as conn:
                conn.execute(
                    "UPDATE llm_account SET pools = %s WHERE name = 'codex'",
                    (list(before.pools),),
                )

    def test_carrier_shape_keeps_rate_limit_working(self, store: Any) -> None:
        pools = {p.provider: p for p in list_pools(store)}
        for p in pools.values():
            assert p.capacity == 1
            assert p.refill_per_sec == 1.0
            assert p.tokens == 1
            assert p.cls == "llm-api"
            assert p.daily_cap is None

    def test_reported_values_null_except_devin_sessions(self, store: Any) -> None:
        pools = {p.provider: p for p in list_pools(store)}
        assert pools["llm:devin:sessions"].limit_reported == 1
        assert pools["llm:devin:sessions"].unit == "sessions"
        for key in (
            "llm:claude-sub:5h",
            "llm:claude-sub:7d",
            "llm:codex:5h",
            "llm:codex:weekly",
            "llm:kimi:5h",
            "llm:kimi:monthly",
            "llm:devin:acu",
            "llm:openrouter:credits",
            *AGY_POOLS,
        ):
            assert pools[key].limit_reported is None
            assert pools[key].used_reported is None
            assert pools[key].reported_at is None

    def test_reset_rules_seeded(self, store: Any) -> None:
        pools = {p.provider: p for p in list_pools(store)}
        assert pools["llm:claude-sub:5h"].reset_rule == "rolling:18000"
        assert pools["llm:claude-sub:7d"].reset_rule == "rolling:604800"
        assert pools["llm:codex:weekly"].reset_rule == "rolling:604800"
        assert pools["llm:codex:5h"].reset_rule == "rolling:18000"
        assert pools["llm:kimi:5h"].reset_rule == "rolling:18000"
        assert pools["llm:kimi:5h"].unit == "percent"
        assert pools["llm:kimi:monthly"].reset_rule == "rolling:2592000"
        assert pools["llm:kimi:monthly"].unit == "percent"
        assert pools["llm:devin:sessions"].reset_rule is None
        acu = pools["llm:devin:acu"]
        assert acu.reset_rule == "calendar:weekly:sun:08:00@Etc/UTC"
        assert acu.unit == "acu"
        rule = parse_reset_rule(acu.reset_rule or "")
        assert isinstance(rule, CalendarReset)
        assert (rule.period, rule.weekday, rule.hour, rule.minute) == (
            "weekly",
            6,
            8,
            0,
        )

    def test_host_rows_excluded(self, store: Any) -> None:
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO external_rate_limits (provider, capacity, "
                "refill_per_sec, tokens) VALUES ('host:example.com', 1, 1.0, 1) "
                "ON CONFLICT (provider) DO NOTHING"
            )
        pools = {p.provider for p in list_pools(store)}
        assert "host:example.com" not in pools


class TestParseResetRule:
    def test_rolling_round_trips(self) -> None:
        rule = parse_reset_rule("rolling:18000")
        assert rule == RollingReset(18000)
        assert format_reset_rule(rule) == "rolling:18000"

    def test_calendar_daily_round_trips(self) -> None:
        text = "calendar:daily:00:00@UTC"
        rule = parse_reset_rule(text)
        assert isinstance(rule, CalendarReset)
        assert rule.period == "daily"
        assert rule.hour == 0 and rule.minute == 0
        assert rule.tz == "UTC"
        assert format_reset_rule(rule) == text

    def test_calendar_weekly_round_trips(self) -> None:
        text = "calendar:weekly:mon:09:30@America/New_York"
        rule = parse_reset_rule(text)
        assert isinstance(rule, CalendarReset)
        assert rule.weekday == 0
        assert format_reset_rule(rule) == text

    def test_calendar_monthly_round_trips(self) -> None:
        text = "calendar:monthly:1:00:00@UTC"
        rule = parse_reset_rule(text)
        assert isinstance(rule, CalendarReset)
        assert rule.day_of_month == 1
        assert format_reset_rule(rule) == text

    def test_expires_round_trips(self) -> None:
        text = "expires:2026-11-30T00:00:00Z"
        rule = parse_reset_rule(text)
        assert isinstance(rule, ExpiresReset)
        assert rule.at == datetime(2026, 11, 30, tzinfo=UTC)
        assert format_reset_rule(rule) == text

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "garbage",
            "rolling:",
            "rolling:0",
            "rolling:-5",
            "rolling:abc",
            "calendar:yearly:00:00@UTC",
            "calendar:daily:00:00",
            "calendar:daily:25:00@UTC",
            "calendar:daily:00:00@Not/A_Zone",
            "calendar:weekly:oops:00:00@UTC",
            "calendar:monthly:31:00:00@UTC",
            "expires:not-a-timestamp",
            "expires:2026-11-30T00:00:00",
        ],
    )
    def test_refuses_garbage(self, text: str) -> None:
        with pytest.raises(ValueError):
            parse_reset_rule(text)


class TestNextReset:
    def test_rolling_adds_seconds(self) -> None:
        now = datetime(2026, 1, 1, tzinfo=UTC)
        rule = RollingReset(18000)
        assert next_reset(rule, now) == datetime(2026, 1, 1, 5, 0, 0, tzinfo=UTC)

    def test_expires_returns_fixed_instant(self) -> None:
        at = datetime(2026, 11, 30, tzinfo=UTC)
        rule = ExpiresReset(at)
        now = datetime(2026, 1, 1, tzinfo=UTC)
        assert next_reset(rule, now) == at

    def test_daily_calendar_across_tz_boundary(self) -> None:
        # 2026-01-01T03:00:00Z is 2025-12-31T22:00:00 in America/New_York
        # (EST, UTC-5) — the local calendar day is still Dec 31. The next
        # 00:00 America/New_York reset is Jan 1 00:00 local = 05:00Z.
        rule = parse_reset_rule("calendar:daily:00:00@America/New_York")
        now = datetime(2026, 1, 1, 3, 0, 0, tzinfo=UTC)
        got = next_reset(rule, now)
        assert got == datetime(2026, 1, 1, 5, 0, 0, tzinfo=UTC)

    def test_daily_calendar_same_utc_day_when_past_anchor(self) -> None:
        rule = parse_reset_rule("calendar:daily:00:00@UTC")
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        got = next_reset(rule, now)
        assert got == datetime(2026, 1, 2, 0, 0, 0, tzinfo=UTC)

    def test_weekly_calendar_next_occurrence(self) -> None:
        # 2026-01-01 is a Thursday; next Monday 00:00 UTC is 2026-01-05.
        rule = parse_reset_rule("calendar:weekly:mon:00:00@UTC")
        now = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        got = next_reset(rule, now)
        assert got == datetime(2026, 1, 5, 0, 0, 0, tzinfo=UTC)

    def test_monthly_calendar_rolls_to_next_month(self) -> None:
        rule = parse_reset_rule("calendar:monthly:1:00:00@UTC")
        now = datetime(2026, 1, 15, 0, 0, 0, tzinfo=UTC)
        got = next_reset(rule, now)
        assert got == datetime(2026, 2, 1, 0, 0, 0, tzinfo=UTC)

    def test_monthly_calendar_rolls_year_boundary(self) -> None:
        rule = parse_reset_rule("calendar:monthly:1:00:00@UTC")
        now = datetime(2026, 12, 15, 0, 0, 0, tzinfo=UTC)
        got = next_reset(rule, now)
        assert got == datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)

    def test_naive_now_rejected(self) -> None:
        rule = RollingReset(60)
        with pytest.raises(ValueError):
            next_reset(rule, datetime(2026, 1, 1))


def _rolling(rule: str | None, resets_at: datetime | None) -> Pool:
    return Pool(
        provider="llm:codex:5h",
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
        source=None,
        confidence=None,
        reset_rule=rule,
        resets_at=resets_at,
        expires_at=None,
        parked_until=None,
        stale=True,
    )


class TestWindowLeftPct:
    NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)

    @pytest.mark.parametrize(
        ("rule", "left", "want"),
        [
            ("rolling:18000", timedelta(hours=2.5), 50.0),
            ("rolling:18000", timedelta(hours=5), 100.0),
            ("rolling:18000", timedelta(hours=9), 100.0),
            ("rolling:604800", timedelta(days=7) / 4, 25.0),
        ],
    )
    def test_rolling_fraction_is_clamped(
        self, rule: str, left: timedelta, want: float
    ) -> None:
        assert window_left_pct(
            _rolling(rule, self.NOW + left), self.NOW
        ) == pytest.approx(want)

    @pytest.mark.parametrize(
        ("rule", "offset"),
        [
            ("calendar:weekly:sun:08:00@Etc/UTC", timedelta(hours=1)),
            ("expires:2027-01-01T00:00:00Z", timedelta(hours=1)),
            (None, timedelta(hours=1)),
            ("garbage", timedelta(hours=1)),
            ("rolling:18000", None),
            ("rolling:18000", timedelta(0)),
            ("rolling:18000", timedelta(hours=-1)),
        ],
    )
    def test_none_outside_a_live_rolling_window(
        self, rule: str | None, offset: timedelta | None
    ) -> None:
        resets = None if offset is None else self.NOW + offset
        assert window_left_pct(_rolling(rule, resets), self.NOW) is None
