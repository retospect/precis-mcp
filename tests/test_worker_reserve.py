"""The shared floor reservation step uses the real ledger and stub probes."""

from __future__ import annotations

import ast
import inspect
from typing import Any
from unittest.mock import Mock

import pytest

from precis.testing import jobrun as fixtures
from precis.workers.claim_runs import Admission
from precis_jobrun import slots as ledger
from precis_jobrun.slots import SlotLocks
from precis_worker import budget
from precis_worker import reserve as shared
from precis_worker.reserve import (
    NOTHING,
    Demand,
    Hold,
    Probes,
    Site,
    admission,
    reserve_floor,
)
from tests import test_claim_gates as gates_tests
from tests.test_claim_order import _run

job_database = fixtures.job_database
job_connection = fixtures.job_connection
connection = gates_tests.connection
_advertise, _free = gates_tests._advertise, gates_tests._free

HOST = "maple"
STRUCT = {"cpu_milli": 1000, "mem_mb": 2048}
NODE = {"cpu_milli": 4000, "mem_mb": 8192}


def _balances(conn: Any, host: str = HOST) -> dict[str, int]:
    rows = conn.execute(
        "SELECT resource, free FROM resource_slots WHERE host = %s", (host,)
    ).fetchall()
    return dict(rows)


def _site(
    conn: Any,
    name: str = HOST,
    *,
    local: bool = True,
    pressured: bool = False,
    offered: set[str] | None = None,
) -> Site:
    if offered is None:
        offered = set(_balances(conn, name))
    return Site(name=name, offered=offered, local=local, pressured=pressured)


def _demand(footprint: Any = None, requires: dict[str, int] | None = None) -> Demand:
    meta: dict[str, Any] = {"job_type": "demo", "requires": requires, "params": {}}
    if footprint is not None:
        meta["footprint_req"] = footprint
    declared = budget.declared(meta)
    assert declared is not None
    return Demand(meta=meta, implicit=dict(requires or {}))


def _probes(**changes: Any) -> Probes:
    values: dict[str, Any] = dict(
        predict=Mock(return_value={}),
        affinity=Mock(side_effect=AssertionError("affinity not expected")),
        dark=Mock(side_effect=AssertionError("dark not expected")),
        live=Mock(return_value=(None, None)),
    )
    values.update(changes)
    return Probes(**values)


def _try(conn: Any, demand: Demand, probes: Probes | None = None, **site: Any):
    return reserve_floor(
        SlotLocks(conn), demand, _site(conn, **site), probes or _probes()
    )


def test_the_larger_floor_per_resource_is_debited_once(connection: Any) -> None:
    """The worker debits the larger requirement for each resource exactly once."""
    _advertise(connection, {**NODE, "gpu": 1})
    probes = _probes()
    hold = _try(connection, _demand(dict(STRUCT), {"mem_mb": 3072, "gpu": 1}), probes)
    want = {"cpu_milli": 1000, "mem_mb": 3072, "gpu": 1}
    assert hold == Hold({"host": HOST, "slots": want}, (), True)
    assert isinstance(probes.predict, Mock)
    probes.predict.assert_called_once_with(want)
    assert isinstance(probes.live, Mock)
    probes.live.assert_called_once_with({"mem_mb": 3072})
    assert _balances(connection) == {"cpu_milli": 3000, "mem_mb": 5120, "gpu": 0}


@pytest.mark.parametrize(("predicted", "mem"), [(1024, 2048), (4096, 4096)])
def test_a_prediction_raises_but_never_lowers_the_floor(
    connection: Any, predicted: int, mem: int
) -> None:
    """The memory debit is the larger of the declared floor and the predicted need."""
    _advertise(connection, NODE)
    probes = _probes(predict=Mock(return_value={"mem_mb": predicted}))
    hold = _try(connection, _demand(dict(STRUCT)), probes)
    assert (
        hold is not None
        and hold.reserved is not None
        and hold.reserved["slots"] == {**STRUCT, "mem_mb": mem}
    )
    assert _free(connection, "mem_mb") == 8192 - mem


def test_a_structured_run_never_reserves_on_another_host(connection: Any) -> None:
    """Remote placement refuses a structured request after one prediction and no debit."""
    _advertise(connection, NODE, host="cedar")
    probes = _probes(live=Mock(side_effect=AssertionError("no debit")))
    assert (
        _try(connection, _demand(dict(STRUCT)), probes, name="cedar", local=False)
        is None
    )
    assert isinstance(probes.predict, Mock)
    probes.predict.assert_called_once()  # original order predicts first
    assert _balances(connection, "cedar") == NODE


@pytest.mark.parametrize(
    "extra", [{"gpu": 1}, {"scratch_mb": 1}, {"account": {"account:absent": 1}}]
)
def test_an_unadvertised_structured_dimension_holds_the_run(
    connection: Any, extra: dict[str, Any]
) -> None:
    """An unadvertised GPU, scratch or account requirement prevents any debit."""
    _advertise(connection, NODE)
    assert _try(connection, _demand({**STRUCT, **extra})) is None
    assert _balances(connection) == NODE


def test_an_account_conflict_debits_nothing_and_a_neighbor_still_fits(
    connection: Any,
) -> None:
    """A spent account blocks a second charge and leaves unrelated memory available."""
    _advertise(connection, {**NODE, "account:synthetic": 1})
    locks = SlotLocks(connection)
    coded = _demand({**STRUCT, "account": {"account:synthetic": 1}})
    assert reserve_floor(locks, coded, _site(connection), _probes()) is not None
    after = _balances(connection)
    assert reserve_floor(locks, coded, _site(connection), _probes()) is None
    assert _balances(connection) == after
    assert reserve_floor(locks, _demand(dict(STRUCT)), _site(connection), _probes())
    assert _free(connection, "mem_mb") == 8192 - 2 * 2048


def test_capacity_shrink_under_an_active_debit_refuses_only_what_no_longer_fits(
    connection: Any,
) -> None:
    """After free memory falls to 1024, a request for 3072 waits and 1024 still fits."""
    _advertise(connection, NODE)
    locks = SlotLocks(connection)
    big = _demand({"cpu_milli": 1000, "mem_mb": 3072})
    assert reserve_floor(locks, big, _site(connection), _probes()) is not None
    connection.execute(
        "UPDATE resource_slots SET capacity = 4096, free = 1024 "
        "WHERE host = %s AND resource = 'mem_mb'",
        (HOST,),
    )
    assert reserve_floor(locks, big, _site(connection), _probes()) is None
    assert _balances(connection) == {"cpu_milli": 3000, "mem_mb": 1024}
    small = _demand({"cpu_milli": 1000, "mem_mb": 1024})
    assert reserve_floor(locks, small, _site(connection), _probes()) is not None
    assert _balances(connection) == {"cpu_milli": 2000, "mem_mb": 0}


def test_a_live_veto_sees_the_debit_and_returns_every_unit(connection: Any) -> None:
    """A veto following the memory and VRAM debit refunds every unit."""
    _advertise(connection, {**NODE, "gpu": 1, "vram_mb": 4096})
    before = _balances(connection)
    seen: list[dict[str, int]] = []

    def decline(units: dict[str, int]) -> tuple[str, None]:
        seen.append(_balances(connection))
        return "mem_mb", None

    live = Mock(side_effect=decline)
    demand = _demand({**STRUCT, "gpu": 1, "vram_mb": 1024})
    assert _try(connection, demand, _probes(live=live)) is None
    live.assert_called_once_with({"mem_mb": 2048, "vram_mb": 1024})
    assert seen[0]["gpu"] == 0 and seen[0]["vram_mb"] == 3072
    assert _balances(connection) == before


def test_the_admitted_card_is_kept_in_the_receipt(connection: Any) -> None:
    """The card returned by the live probe is stored as gpu_card on the reservation."""
    _advertise(connection, {**NODE, "gpu": 1, "vram_mb": 4096})
    demand = _demand({**STRUCT, "gpu": 1, "vram_mb": 1024})
    hold = _try(connection, demand, _probes(live=Mock(return_value=(None, 1))))
    assert (
        hold is not None
        and hold.reserved is not None
        and hold.reserved["gpu_card"] == 1
    )


def test_a_failing_probe_after_the_debit_is_undone_by_the_callers_savepoint(
    connection: Any,
) -> None:
    """A live probe error propagates and the enclosing transaction restores every balance."""
    _advertise(connection, NODE)
    live = Mock(side_effect=RuntimeError("probe failed"))
    with pytest.raises(RuntimeError), connection.transaction():
        _try(connection, _demand(dict(STRUCT)), _probes(live=live))
    assert _balances(connection) == NODE


def test_a_lost_race_inside_the_debit_rolls_back_earlier_rows(
    connection: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exhausted row still blocks the debit when the lock check passes."""
    _advertise(connection, {"alpha": 2, "omega": 1})
    connection.execute("UPDATE resource_slots SET free = 0 WHERE resource = 'omega'")
    before = _balances(connection)
    monkeypatch.setattr(SlotLocks, "prepare", lambda self, host, units, *, debit: True)
    assert _try(connection, _demand(None, {"alpha": 2, "omega": 1})) is None
    assert _balances(connection) == before


def test_the_pass_lock_order_is_checked_before_any_balance_moves(
    connection: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lock check sees the entire floor and debit flag before any balance changes."""
    _advertise(connection, NODE)
    seen: list[tuple[Any, ...]] = []
    real = SlotLocks.prepare

    def spy(self: SlotLocks, host: str, units: Any, *, debit: bool) -> bool:
        seen.append((host, dict(units), debit, _balances(connection)))
        return real(self, host, units, debit=debit)

    monkeypatch.setattr(SlotLocks, "prepare", spy)
    assert _try(connection, _demand(dict(STRUCT))) is not None
    assert seen == [(HOST, STRUCT, True, NODE)]


def test_pressure_holds_reserving_work_but_not_an_empty_demand(connection: Any) -> None:
    """Under memory pressure an empty demand passes and a GPU request waits."""
    _advertise(connection, {"gpu": 1})
    assert _try(connection, _demand(), pressured=True) is NOTHING
    assert _try(connection, _demand(None, {"gpu": 1}), pressured=True) is None
    assert _free(connection, "gpu") == 1


@pytest.mark.parametrize("wait", [True, False])
def test_an_unserved_model_asks_the_affinity_probe_once(
    connection: Any, wait: bool
) -> None:
    """One affinity check gets the sorted missing tokens and can defer the run."""
    affinity = Mock(return_value=not wait)
    demand = _demand(None, {"llm:b": 1, "llm:a": 1})
    hold = _try(connection, demand, _probes(affinity=affinity), offered=set())
    affinity.assert_called_once_with(["llm:a", "llm:b"])
    assert hold == (None if wait else Hold(None, (), True))


@pytest.mark.parametrize("dark", [True, False])
def test_a_dropped_token_waits_only_while_the_host_is_recently_dark(
    connection: Any, dark: bool
) -> None:
    """Only a live host debits the GPU and reports the missing tokens in order."""
    _advertise(connection, {"gpu": 1})
    probe = Mock(return_value=dark)
    hold = _try(
        connection,
        _demand(None, {"omega": 1, "alpha": 1, "gpu": 1}),
        _probes(dark=probe),
    )
    probe.assert_called_once_with(["alpha", "omega"])
    if dark:
        assert hold is None and _free(connection, "gpu") == 1
    else:
        assert hold == Hold(
            {"host": HOST, "slots": {"gpu": 1}}, ("alpha", "omega"), True
        )


@pytest.mark.parametrize(
    "offered",
    [
        set(),
        {"cpu_milli"},
        {"cpu_milli", "mem_mb"},
        {"cpu_milli", "mem_mb", "gpu", "vram_mb"},
    ],
)
@pytest.mark.parametrize("predicted", [{}, {"mem_mb": 4096}, {"vram_mb": 512}])
def test_an_accepted_structured_run_always_carries_a_debit(
    connection: Any, offered: set[str], predicted: dict[str, int]
) -> None:
    """An accepted structured job carries a debit covering every required resource."""
    _advertise(connection, {**NODE, "gpu": 1, "vram_mb": 4096})
    probes = _probes(predict=Mock(return_value=predicted))
    hold = _try(connection, _demand(dict(STRUCT)), probes, offered=offered)
    assert (hold is not None) == ({*STRUCT, *predicted} <= offered)
    if hold is not None:
        assert (
            hold.needed
            and hold.reserved is not None
            and set(STRUCT) <= set(hold.reserved["slots"])
        )


def test_the_receipt_becomes_the_original_take_request() -> None:
    """Each admission outcome maps to its corresponding take request."""
    receipt = {"host": HOST, "slots": {"gpu": 1}}
    assert admission(NOTHING, False) == Admission()
    assert admission(Hold(None, ("a",), True), False) == Admission(
        data={"requires_dropped": ["a"]}
    )
    assert admission(Hold(receipt, (), True), True) == Admission(
        reserved=receipt, data={"requires_dropped": None}, renewable=True
    )


def test_gates_hand_the_reservation_host_snapshot_to_the_step(
    connection: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Admission passes the remote host, its GPU offer and the implicit GPU requirement."""
    _advertise(connection, {"gpu": 1}, host="cedar")
    spy = Mock(wraps=shared.reserve_floor)
    monkeypatch.setattr(shared, "reserve_floor", spy)
    run = _run(target_host="cedar", requires={"gpu": 1})
    assert gates_tests._gates(connection).admit(run, False) == Admission(
        reserved={"host": "cedar", "slots": {"gpu": 1}}, data={"requires_dropped": None}
    )
    [(_, demand, site, _)] = [c.args for c in spy.call_args_list]
    assert site == Site(name="cedar", offered={"gpu"}, local=False, pressured=False)
    assert (budget.declared(demand.meta), demand.implicit) == ({}, {"gpu": 1})


def test_the_step_imports_no_application_module() -> None:
    """The reservation module imports no precis package other than precis_jobrun."""
    tree = ast.parse(inspect.getsource(shared))
    found = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    found |= {
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names
    }
    allowed = {"precis_jobrun"}
    assert {m for m in found if m.startswith("precis")} <= allowed


def test_application_paths_reuse_the_same_ledger_and_policy_objects() -> None:
    """Application modules expose the identical reserve, release, maximum and available functions."""
    from precis.store import _resource_slots_ops as ops
    from precis.workers import claim_budget, claim_gates

    assert claim_gates.shared is shared

    for name in ("reserve_resource_slots", "release_resource_slots"):
        assert getattr(ops, name) is getattr(ledger, name)
        assert getattr(shared.ledger, name) is getattr(ledger, name)
    for name in ("maximum", "available"):
        assert (
            getattr(claim_budget, name)
            is getattr(budget, name)
            is getattr(shared.budget, name)
        )


def test_a_structured_demand_without_a_declared_floor_is_refused(
    connection: Any,
) -> None:
    """An empty footprint request returns None without reaching the live probe."""
    demand = Demand(meta={"footprint_req": {}}, implicit={})
    probes = _probes(live=Mock(side_effect=AssertionError("no debit")))
    assert _try(connection, demand, probes) is None


def test_confirm_observes_the_largest_floor_and_can_refuse_the_debit(
    connection: Any,
) -> None:
    """A higher floor during confirmation restores all balances on refusal."""
    _advertise(connection, NODE)
    before = _balances(connection)
    seen: list[dict[str, int]] = []

    def changed(units: dict[str, int]) -> bool:
        assert _balances(connection) == {"cpu_milli": 3000, "mem_mb": 4096}
        seen.append(units)
        return False

    probes = _probes(confirm=changed, predict=lambda floor: {"mem_mb": 4096})
    assert _try(connection, _demand(dict(STRUCT)), probes) is None
    assert seen == [{"mem_mb": 4096, "cpu_milli": 1000}]
    assert _balances(connection) == before


@pytest.mark.parametrize("value", [NOTHING, Hold(None, ("late",), True)])
def test_a_structured_grant_requires_its_debit(value: Hold) -> None:
    """A structured admission without a reservation receipt raises ValueError."""
    with pytest.raises(ValueError, match="requires a reservation"):
        admission(value, True)
