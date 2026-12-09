"""Lane-table fixtures for the ``llm_account``-derived lanes (td568401 S1c).

``SEED_LANES`` is the permanent pin: a literal copy of the table the
``llm_account`` rows must keep deriving, row for row, order included —
the launchable-adapter rows only (``metered`` stays an account
row, pinned in ``tests/test_llm_accounts.py``; ``kimi`` derives a lane
but stays disabled until an operator lights the row). ``use_lanes`` stands an
arbitrary table for fake-store tests by patching
``precis.utils.llm.accounts.list_accounts`` — ``lanes.load_lanes`` reads
the seam through the module attribute, so no test here needs a DB. A
stood lane on an unlaunchable adapter derives to nothing.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from typing import Any

import pytest

from precis.plans.lanes import ANY_CLASS, COST_FREE, Lane
from precis.utils.llm.accounts import Account

#: Literal copy of the seed the ``llm_account`` rows derive (migration
#: 0280 + 0283): the preference order rides ``lane_rank``, and
#: ``credential_pool`` carries the account's ``plan`` (nothing reads it).
SEED_LANES: tuple[Lane, ...] = (
    Lane(
        name="devin",
        adapter="devin_tree",
        credential_pool="free-promo",
        cap=3,
        task_classes=frozenset({"code", "review", "validate"}),
        enabled=True,
        vendor="cognition",
        models=("swe-2-medium", "swe-2-high", "swe-2-max"),
        default_model="swe-2-high",
        cost_class=COST_FREE,
    ),
    Lane(
        name="codex",
        adapter="codex_exec",
        credential_pool="subscription",
        cap=1,
        task_classes=frozenset({"review", "validate"}),
        enabled=True,
        vendor="openai",
    ),
    Lane(
        name="claude-sub",
        adapter="claude_p",
        credential_pool="subscription",
        cap=2,
        task_classes=frozenset({ANY_CLASS}),
        vendor="anthropic",
        models=(
            "claude-haiku-5-5",
            "claude-sonnet-5-5",
            "claude-opus-5-5",
        ),
        default_model="claude-sonnet-5-5",
        model_prefix="claude-",
    ),
    # The ``kimi`` account row (adapter ``kimi_tree``, lane_rank 40)
    # derives since td573681 — and stays disabled: nothing lights the row
    # in this tree, so the lane never offers a slot.
    Lane(
        name="kimi",
        adapter="kimi_tree",
        credential_pool="subscription",
        cap=1,
        task_classes=frozenset({"code", "docs"}),
        enabled=False,
        vendor="moonshot",
    ),
)


def seed_lane(name: str) -> Lane:
    """The ``SEED_LANES`` row called ``name``."""
    return next(ln for ln in SEED_LANES if ln.name == name)


def _account_of(
    lane: Lane,
    rank: int,
    entitlement: dict[str, Any] | None = None,
    pools: tuple[str, ...] = (),
) -> Account:
    """The ``llm_account`` row that derives back to ``lane``."""
    # Lane health fields (gr588221): carried when both sides grew them —
    # the field filter keeps a lane/account pair built before the columns
    # landed from breaking on the unexpected kwarg.
    acct_fields = {f.name for f in dataclasses.fields(Account)}
    health = {
        f: getattr(lane, f, None)
        for f in (
            "parked_reason",
            "parked_at",
            "health_checked_at",
            "health_outcome",
        )
        if f in acct_fields
    }
    return Account(
        name=lane.name,
        vendor=lane.vendor,
        plan=lane.credential_pool,
        adapter=lane.adapter,
        profile=None,
        api_key_ref=None,
        concurrency=lane.cap,
        task_classes=tuple(sorted(lane.task_classes)),
        models=lane.models,
        default_model=lane.default_model,
        enabled=lane.enabled,
        entitlement=entitlement or {},
        privacy={},
        promo_expiry=None,
        pools=pools,
        updated_at=datetime.now(UTC),
        lane_rank=rank,
        **health,
    )


def use_lanes(
    monkeypatch: pytest.MonkeyPatch,
    *table: Lane,
    entitlements: dict[str, dict[str, Any]] | None = None,
    pools: dict[str, tuple[str, ...]] | None = None,
    pool_rows: tuple[Any, ...] = (),
) -> tuple[Lane, ...]:
    """Stand ``table`` (default :data:`SEED_LANES`) as the lane table:
    patch ``accounts.list_accounts`` to return rows that derive to it —
    rank = position. ``entitlements`` maps a lane name to its account
    row's ``entitlement`` (e.g. ``rung_caps`` for spend caps, gr599486);
    ``pools`` maps a lane name to its row's ``llm:<account>:<window>``
    pool keys (td572037); ``pool_rows`` are the ``accounts.list_pools``
    rows ``load_lanes`` reads for their parks (gr8888343; none by
    default, so a fake store is never asked). Returns the lanes for
    lookups."""
    from precis.utils.llm import accounts

    lanes = table or SEED_LANES
    ents = entitlements or {}
    acct_pools = pools or {}
    rows = [
        _account_of(lane, i, ents.get(lane.name), acct_pools.get(lane.name, ()))
        for i, lane in enumerate(lanes)
    ]
    monkeypatch.setattr(accounts, "list_accounts", lambda store: list(rows))
    if acct_pools:
        monkeypatch.setattr(accounts, "list_pools", lambda store: list(pool_rows))
    return lanes


__all__ = ["SEED_LANES", "seed_lane", "use_lanes"]
