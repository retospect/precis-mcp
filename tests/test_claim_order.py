"""Claim ordering uses only runs, supplied policy and a fixed instant."""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from precis.jobapi import Run
from precis.utils.dispatch_score import (
    CLAIM_BAND_META_KEY,
    FINISH_FIRST_SCORE,
    RELEASE_CLAIM_BAND,
)
from precis.workers.claim_order import Policy, Ranking, lane
from precis_worker import order

_NOW = datetime(2026, 12, 6, 12, tzinfo=UTC)


def _run(*, age: float = 0, **overrides: Any) -> Run:
    return replace(
        Run(
            id=1,
            record=None,
            attempt=1,
            retry_of=None,
            parent=None,
            job_type="demo",
            executor="demo",
            target_host=None,
            params={},
            requires={},
            origin="background",
            share_key=None,
            prio=5,
            score=None,
            idem_key=None,
            state="queued",
            queued_at=_NOW - timedelta(seconds=age),
            due_at=_NOW,
            wake=None,
            claimed_by=None,
            claimed_at=None,
            lease_until=None,
            code=None,
            reclaims=0,
            reserved=None,
            handle=None,
            handle_open=False,
            deadline=None,
            started_at=None,
            finished_at=None,
            error=None,
            footprint=None,
            summary=None,
            data=None,
            created_at=_NOW,
            created_by="test",
        ),
        **overrides,
    )


def _policy(**overrides: Any) -> Policy:
    return replace(
        Policy(
            class_rank=True,
            age_step_s=10.0,
            class_age_s=100.0,
            factory_types=frozenset({"factory"}),
            release_types=frozenset({"release"}),
            lane_weights={},
            eligible_lanes=frozenset(),
            host_count={},
            warm_model={},
            default_host="maple",
            background_every=10,
            charge_s=60.0,
            requires=lambda run: run.requires or {},
            model=lambda run: (run.params or {}).get("model"),
        ),
        **overrides,
    )


def test_native_ranking_uses_only_the_supplied_policy() -> None:
    """The host controls its class marker, preferred jobs and fallback score."""
    host = _policy()
    run = _run(
        job_type="land_slice",
        data={CLAIM_BAND_META_KEY: RELEASE_CLAIM_BAND},
        origin="background",
    )
    ordinary = replace(
        host.resolved(),
        release=lambda _: False,
        preferred=frozenset({"land_slice"}),
        unscored=lambda _: 7.25,
    )
    native = order.Ranking([run], now=_NOW, policy=ordinary, usage={}, ticks=0)
    app = Ranking([run], now=_NOW, policy=host, usage={}, ticks=0)
    assert native.key(run)[1:5] == (3, 0, 0, -7.25)
    assert app.key(run)[1:5] == (2.5, 1, 0, -FINISH_FIRST_SCORE)
    explicit = replace(run, score=0.0)
    assert native.key(explicit)[4] == app.key(explicit)[4] == 0.0


def _ranking(
    runs: Sequence[Run],
    *,
    policy: Policy | None = None,
    usage: Mapping[str, float] | None = None,
    ticks: int = 0,
) -> Ranking:
    return Ranking(
        runs, now=_NOW, policy=policy or _policy(), usage=usage or {}, ticks=ticks
    )


def test_an_explicit_lane_overrides_the_job_type_and_pass() -> None:
    assert lane(_run(share_key="shared", params={"pass": "scan"})) == "shared"


@pytest.mark.parametrize("share_key", [None, ""])
def test_an_empty_lane_falls_back_to_the_job_type_and_pass(
    share_key: str | None,
) -> None:
    assert lane(_run(share_key=share_key, params={"pass": "scan"})) == "demo:scan"
    assert lane(_run(share_key=share_key)) == "demo"


@pytest.mark.parametrize("params", [None, [], {"pass": None}, {"pass": 0}])
def test_only_a_non_null_pass_discriminates_the_fallback_lane(params: Any) -> None:
    expected = "demo:0" if params == {"pass": 0} else "demo"
    assert lane(_run(params=params)) == expected


def test_prio_one_precedes_every_class_when_scarcity_is_equal() -> None:
    runs = [
        _run(id=i, origin=o)
        for i, o in enumerate(("human", "agent", "recurring", "background"), 2)
    ]
    runs.append(_run(id=6, job_type="release"))
    preempt = _run(prio=1)
    assert _ranking([*runs, preempt]).next() == preempt


def test_non_preempting_classes_order_human_agent_recurring_release_background() -> (
    None
):
    runs = [
        _run(id=5),
        _run(id=4, job_type="release"),
        _run(id=3, origin="recurring"),
        _run(id=2, origin="agent"),
        _run(id=1, origin="human"),
    ]
    ranking = _ranking(runs)
    assert [ranking.next() for _ in runs] == list(reversed(runs))


@pytest.mark.parametrize(
    "age, expected", [(99, 3.0), (100, 2.0), (200, 2.0), (10000, 2.0)]
)
@pytest.mark.parametrize("origin", ["human", "agent", "recurring"])
def test_background_promotes_one_class_per_interval_but_never_above_recurring(
    age: float, expected: float, origin: str
) -> None:
    background = _run(age=age)
    ranking = _ranking([background, _run(id=2, origin=origin)])
    assert ranking.key(background)[1] == expected


def test_a_background_only_queue_keeps_its_own_class_as_the_promotion_floor() -> None:
    run = _run(age=10000)
    assert _ranking([run]).key(run)[1] == 3.0


def test_a_release_waiter_freezes_every_class_at_its_base() -> None:
    runs = [
        _run(id=i, origin=o, age=10000)
        for i, o in enumerate(("human", "agent", "recurring", "background"), 1)
    ]
    release = _run(id=5, job_type="release", age=10000)
    ranking = _ranking([*runs, release])
    assert [ranking.key(run)[1] for run in [*runs, release]] == [0, 1, 2, 3, 2.5]


@pytest.mark.parametrize(
    "fields",
    [{"job_type": "release"}, {"data": {CLAIM_BAND_META_KEY: RELEASE_CLAIM_BAND}}],
)
def test_release_is_recognised_by_type_or_data_even_with_a_human_origin(
    fields: dict[str, Any],
) -> None:
    run = _run(origin="human", **fields)
    assert _ranking([run]).key(run)[1] == 2.5


def test_a_prio_one_release_does_not_freeze_promotion_or_set_the_top_class() -> None:
    background = _run(age=10000)
    release = _run(id=2, prio=1, job_type="release")
    ranking = _ranking([background, release, _run(id=3, origin="recurring")])
    assert ranking.key(background)[1] == 2.0
    ranking = _ranking([background, release])
    assert ranking.key(background)[1] == 3.0


def test_factory_preference_precedes_other_rules_inside_a_class() -> None:
    bulk = _run(score=100, age=101)
    factory = _run(id=2, job_type="factory", score=0)
    assert _ranking([bulk, factory]).next() == factory


def test_class_rank_precedes_factory_preference() -> None:
    human = _run(origin="human")
    factory = _run(id=2, job_type="factory")
    assert _ranking([factory, human]).next() == human


@pytest.mark.parametrize("age, first", [(100, False), (101, True)])
def test_a_stamped_run_enters_the_age_bucket_only_after_the_class_age(
    age: float, first: bool
) -> None:
    old = _run(age=age, score=0)
    hot = _run(id=2, score=100)
    assert _ranking([old, hot]).next() == (old if first else hot)


@pytest.mark.parametrize("age, bucket", [(100, 0), (101, 0), (200, 0), (201, -1)])
def test_time_spent_promoting_does_not_count_again_in_the_age_bucket(
    age: float, bucket: int
) -> None:
    run = _run(age=age, score=0)
    ranking = _ranking([run, _run(id=2, origin="recurring")])
    assert ranking.key(run)[3] == bucket


@pytest.mark.parametrize("job_type", ["demo", "land_slice"])
def test_an_unstamped_run_never_enters_the_age_bucket(job_type: str) -> None:
    run = _run(job_type=job_type, age=10000)
    assert _ranking([run]).key(run)[3] == 0


def test_a_prio_one_run_uses_plain_waiting_time_for_the_age_bucket() -> None:
    run = _run(prio=1, age=101, score=0)
    assert _ranking([run]).key(run)[1:4] == (-1.0, 1, -1)


def test_higher_scores_precede_lane_deficit_and_prio() -> None:
    hot = _run(id=2, score=1, prio=8, share_key="hot")
    cold = _run(score=0, prio=2, share_key="cold")
    assert _ranking([cold, hot], usage={"hot": 100}).next() == hot


def test_an_unstamped_land_slice_uses_the_finish_first_score() -> None:
    land = _run(id=2, job_type="land_slice")
    other = _run(score=FINISH_FIRST_SCORE - 1)
    ranking = _ranking([other, land])
    assert ranking.key(land)[4] == -FINISH_FIRST_SCORE
    assert ranking.next() == land


def test_an_explicit_zero_score_overrides_the_land_slice_fallback() -> None:
    land = _run(job_type="land_slice", score=0)
    other = _run(id=2, score=1)
    assert _ranking([land, other]).next() == other


def test_an_ordinary_unstamped_run_has_zero_score() -> None:
    run = _run()
    assert _ranking([run]).key(run)[4] == 0


def test_the_lane_owed_more_of_its_weighted_share_precedes_aged_prio() -> None:
    owed = _run(id=2, share_key="owed", prio=8)
    served = _run(share_key="served", prio=2)
    ranking = _ranking(
        [served, owed],
        policy=_policy(lane_weights={"served": 3}),
        usage={"served": 90, "owed": 10},
    )
    assert ranking.key(owed)[5] == pytest.approx(-0.15)
    assert ranking.next() == owed


def test_zero_usage_owes_each_lane_its_weight_share_with_an_unnamed_weight_of_one() -> (
    None
):
    plain = _run(share_key="plain")
    weighted = _run(id=2, share_key="weighted")
    ranking = _ranking(
        [plain, weighted, _run(id=3, share_key="plain")],
        policy=_policy(lane_weights={"weighted": 3}),
    )
    assert ranking.key(plain)[5] == -0.25
    assert ranking.key(weighted)[5] == -0.75
    assert ranking.next() == weighted


def test_explicit_eligible_lanes_set_the_weight_total_including_unfetched_lanes() -> (
    None
):
    run = _run(share_key="plain")
    ranking = _ranking(
        [run],
        policy=_policy(
            lane_weights={"unfetched": 3},
            eligible_lanes=frozenset({"plain", "unfetched"}),
        ),
    )
    assert ranking.key(run)[5] == -0.25


def test_a_zero_weight_total_uses_one_as_the_denominator() -> None:
    run = _run()
    assert _ranking([run], policy=_policy(lane_weights={"demo": 0})).key(run)[5] == 0


@pytest.mark.parametrize(
    "origin, floor", [("human", 5), ("agent", 5), ("recurring", 2), ("background", 2)]
)
@pytest.mark.parametrize("age", [0, 5, 10, 1000])
def test_prio_ages_continuously_one_band_per_step_down_to_its_class_floor(
    origin: str, floor: float, age: int
) -> None:
    run = _run(origin=origin, prio=8, age=age)
    expected = {0: 8.0, 5: 7.5, 10: 7.0, 1000: floor}[age]
    assert _ranking([run]).key(run)[6] == expected


@pytest.mark.parametrize(
    "origin, prio", [("human", 2), ("agent", 3), ("recurring", 1), ("background", 1)]
)
def test_a_floor_never_makes_a_run_less_urgent_than_its_own_prio(
    origin: str, prio: int
) -> None:
    run = _run(origin=origin, prio=prio, age=1000)
    assert _ranking([run]).key(run)[6] == prio


@pytest.mark.parametrize("age_step", [0, -1])
@pytest.mark.parametrize("class_rank", [True, False])
def test_a_nonpositive_age_step_disables_prio_ageing(
    age_step: float, class_rank: bool
) -> None:
    run = _run(prio=8, age=1000)
    assert (
        _ranking([run], policy=_policy(age_step_s=age_step, class_rank=class_rank)).key(
            run
        )[6]
        == 8
    )


def test_disabling_class_rank_equalises_rank_factory_and_deficit_and_uses_a_one_point_five_floor() -> (
    None
):
    factory = _run(job_type="factory", origin="human", age=1000)
    bulk = _run(id=2, prio=1)
    ranking = _ranking(
        [factory, bulk],
        policy=_policy(class_rank=False, lane_weights={"factory": 10}),
        usage={"factory": 100},
    )
    assert ranking.key(factory)[1:3] == ranking.key(bulk)[1:3] == (0, 0)
    assert ranking.key(factory)[5:7] == (0, 1.5)
    assert ranking.key(bulk)[5:7] == (0, 1)


def test_disabling_class_rank_retains_the_age_bucket_and_score_order() -> None:
    old = _run(score=0, age=101)
    hot = _run(id=2, score=100)
    ranking = _ranking([old, hot], policy=_policy(class_rank=False))
    assert ranking.next() == old
    assert ranking.key(hot)[4] == -100


@pytest.mark.parametrize("class_rank", [True, False])
@pytest.mark.parametrize(
    "target_host, warm_host", [("cedar", "cedar"), (None, "maple")]
)
def test_a_matching_warm_model_on_the_target_or_default_host_breaks_a_fairness_tie(
    target_host: str | None, warm_host: str, class_rank: bool
) -> None:
    cold = _run(params={"model": "cold"}, target_host=target_host)
    warm = _run(id=2, params={"model": "warm"}, target_host=target_host)
    assert (
        _ranking(
            [cold, warm],
            policy=_policy(class_rank=class_rank, warm_model={warm_host: "warm"}),
        ).next()
        == warm
    )


def test_a_model_on_another_host_does_not_give_affinity() -> None:
    run = _run(params={"model": "warm"}, target_host="cedar")
    assert (
        _ranking([run], policy=_policy(warm_model={"maple": "warm"})).key(run)[7] == 1
    )


def test_the_supplied_model_resolver_can_supply_an_implicit_model() -> None:
    run = _run()
    ranking = _ranking(
        [run],
        policy=_policy(model=lambda run: "implicit", warm_model={"maple": "implicit"}),
    )
    assert ranking.key(run)[7] == 0


def test_a_run_without_a_model_has_no_affinity() -> None:
    run = _run()
    assert _ranking([run]).key(run)[7] == 1


def test_aged_prio_precedes_model_affinity() -> None:
    cold = _run(prio=2)
    warm = _run(id=2, params={"model": "warm"})
    ranking = _ranking([warm, cold], policy=_policy(warm_model={"maple": "warm"}))
    assert ranking.next() == cold


@pytest.mark.parametrize("class_rank", [True, False])
def test_scarcity_precedes_class_even_for_a_prio_one_peer(class_rank: bool) -> None:
    rare = _run(id=2, requires={"rare": 1})
    human = _run(origin="human", prio=1, requires={"common": 1})
    assert (
        _ranking(
            [human, rare],
            policy=_policy(class_rank=class_rank, host_count={"rare": 1, "common": 4}),
        ).next()
        == rare
    )


def test_scarcity_uses_the_rarest_resource_without_counting_units_or_unadvertised_resources() -> (
    None
):
    run = _run(requires={"rare": 1, "common": 1000, "missing": 1})
    ranking = _ranking(
        [run], policy=_policy(host_count={"rare": 2, "common": 4, "missing": 0})
    )
    assert ranking.key(run)[0] == -0.5


def test_a_resource_no_host_advertises_adds_no_scarcity() -> None:
    run = _run(requires={"missing": 1})
    assert _ranking([run]).key(run)[0] == 0


def test_the_supplied_requirement_resolver_can_supply_implicit_resources() -> None:
    run = _run()
    ranking = _ranking(
        [run], policy=_policy(requires=lambda run: {"rare": 1}, host_count={"rare": 2})
    )
    assert ranking.key(run)[0] == -0.5


def test_queue_time_then_id_break_the_remaining_ties() -> None:
    runs = [_run(id=1), _run(id=3, age=1), _run(id=2, age=1)]
    ranking = _ranking(runs, policy=_policy(age_step_s=0))
    assert [ranking.next() for _ in runs] == [runs[2], runs[1], runs[0]]


def test_future_queue_times_have_zero_age() -> None:
    run = _run(age=-100)
    assert _ranking([run]).key(run)[6] == 5


def test_naive_queue_times_are_read_as_utc_for_ageing() -> None:
    run = _run(queued_at=(_NOW - timedelta(seconds=10)).replace(tzinfo=None))
    assert _ranking([run]).key(run)[6] == 4


def test_the_background_share_returns_the_oldest_background_despite_factory_and_scarcity() -> (
    None
):
    agent = _run(origin="agent", requires={"rare": 1})
    factory = _run(id=2, job_type="factory")
    old = _run(id=4, age=20)
    tied = _run(id=3, age=20)
    ranking = _ranking(
        [agent, factory, old, tied], ticks=9, policy=_policy(host_count={"rare": 1})
    )
    assert ranking.next() == tied
    assert ranking.ticks == 10
    assert ranking.next() == agent


@pytest.mark.parametrize("fields", [{"origin": "human"}, {"prio": 1}])
def test_a_human_class_or_prio_one_waiter_suppresses_the_background_share(
    fields: dict[str, Any],
) -> None:
    foreground = _run(**fields)
    background = _run(id=2, age=1000)
    assert _ranking([background, foreground], ticks=9).next() == foreground


def test_a_release_with_human_origin_does_not_suppress_the_background_share() -> None:
    release = _run(origin="human", job_type="release")
    background = _run(id=2)
    assert _ranking([release, background], ticks=9).next() == background


def test_a_human_run_stops_suppressing_the_share_after_it_is_removed() -> None:
    human = _run(origin="human")
    agent = _run(id=2, origin="agent")
    background = _run(id=3)
    ranking = _ranking([background, agent, human], policy=_policy(background_every=1))
    assert ranking.next() == human
    assert ranking.next() == background


def test_without_a_background_waiter_the_share_tick_uses_the_normal_order() -> None:
    agent = _run(origin="agent")
    recurring = _run(id=2, origin="recurring")
    ranking = _ranking([recurring, agent], ticks=9)
    assert ranking.next() == agent
    assert ranking.ticks == 10


def test_only_share_ticks_override_the_normal_order_using_the_supplied_interval() -> (
    None
):
    agent = _run(origin="agent")
    background = _run(id=2)
    ranking = _ranking([background, agent], policy=_policy(background_every=3), ticks=1)
    assert ranking.next() == agent
    assert ranking.ticks == 2
    assert ranking.next() == background
    assert ranking.ticks == 3


def test_disabling_class_rank_disables_background_shares_and_tick_advancement() -> None:
    foreground = _run(origin="agent", prio=2)
    background = _run(id=2)
    ranking = _ranking(
        [background, foreground], ticks=9, policy=_policy(class_rank=False)
    )
    assert ranking.next() == foreground
    assert ranking.ticks == 9


def test_claiming_charges_the_supplied_seconds_and_moves_the_next_pick_to_another_lane() -> (
    None
):
    runs = [
        _run(id=1, share_key="a"),
        _run(id=2, share_key="a"),
        _run(id=3, share_key="b"),
    ]
    usage = {"a": 10.0, "b": 10.0}
    ranking = _ranking(runs, usage=usage, policy=_policy(charge_s=20))
    assert ranking.next() == runs[0]
    ranking.claimed(runs[0])
    assert ranking.key(runs[1])[5] == 0.25
    assert ranking.next() == runs[2]
    assert usage == {"a": 10.0, "b": 10.0}


def test_skipped_attempts_advance_ticks_but_do_not_charge_a_lane() -> None:
    runs = [
        _run(id=1, share_key="a"),
        _run(id=2, share_key="a"),
        _run(id=3, share_key="b"),
    ]
    ranking = _ranking(runs)
    assert ranking.next() == runs[0]
    assert ranking.next() == runs[1]
    assert ranking.ticks == 2


def test_pass_wide_class_and_release_values_stay_fixed_after_a_pick() -> None:
    recurring = _run(origin="recurring", score=1)
    background = _run(id=2, age=10000)
    ranking = _ranking([recurring, background])
    assert ranking.next() == recurring
    assert ranking.key(background)[1] == 2
    release = _run(job_type="release")
    ranking = _ranking([release, background])
    assert ranking.next() == release
    assert ranking.key(background)[1] == 3


def test_a_promoted_background_run_still_qualifies_for_the_background_share() -> None:
    agent = _run(origin="agent")
    recurring = _run(id=2, origin="recurring")
    background = _run(id=3, age=1000)
    ranking = _ranking([agent, recurring, background], ticks=9)
    assert ranking.key(background)[1] == 2
    assert ranking.next() == background


def test_later_changes_to_the_callers_usage_mapping_do_not_change_the_pass() -> None:
    run = _run(share_key="a")
    usage = {"a": 10.0, "b": 10.0}
    ranking = _ranking([run, _run(id=2, share_key="b")], usage=usage)
    usage["a"] = 1000.0
    assert ranking.key(run)[5] == 0


def test_the_lane_weight_total_stays_fixed_after_its_only_candidate_is_removed() -> (
    None
):
    a = _run(share_key="a")
    b = _run(id=2, share_key="b")
    ranking = _ranking([a, b])
    assert ranking.next() == a
    assert ranking.key(b)[5] == -0.5


def test_each_run_is_returned_once_then_empty_calls_leave_ticks_unchanged() -> None:
    runs = [_run(id=1), _run(id=2)]
    ranking = _ranking(runs)
    assert ranking.next() == runs[0]
    assert ranking.next() == runs[1]
    assert ranking.next() is None
    assert ranking.next() is None
    assert ranking.ticks == 2
    assert runs == [_run(id=1), _run(id=2)]
