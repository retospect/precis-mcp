"""A fact that changes after the claim snapshot cannot admit a structured run.

Real PostgreSQL, both node claim passes and the real slot ledger. A peer
connection commits each change after the run lock or after the slot debit.
The handler stops before dispatch.
"""

from dataclasses import asdict

import pytest

from precis import jobrun
from precis.workers import claim_gates, state_runs
from precis.workers.nursery import HOST_DARK_SILENCE_MIN
from precis_jobrun import slots
from tests import test_claim_gates as gates
from tests import test_claim_node_capabilities as caps
from tests import test_jobrun_claim as claim
from tests import test_unified_worker_admission as cases
from tests.test_unified_worker_admission import CAP, HOST, ROLES

job_store_connection = cases.job_store_connection
node = cases.node
SMALL, TOKEN, PEER = caps.SMALL, caps.TOKEN, caps.PEER
USED = SMALL.requirements()
PIN = "synthetic_service"


def _put(c, params, role="coding"):
    name, lane = ROLES[role]
    number, created = jobrun.put(
        c,
        name,
        lane,
        "writer",
        params=params,
        data={"footprint_req": asdict(SMALL)},
        due_at=claim.PAST,
        thing=True,
    )
    assert created
    return number


def _expire(c, holder, number):
    """Leave a dead claim without a debit for the restart path."""
    assert jobrun.take(c, number, holder, claim.LEASE)
    cases.fixtures.seed_run_fields(c, number, lease_until=claim.PAST)


def _close(c, *numbers):
    c.rollback()
    for number in numbers:
        state_runs.close(c, number, "failed", force=True)
    c.commit()


def _hook(patch, c, point, change):
    """Commit one peer change after the run lock or after the slot debit."""
    seen: list[int] = []
    fired: list[int] = []
    admit, reserve = claim_gates.Gates.admit, slots.reserve_resource_slots

    def fire(at, conn):
        if at == point and not fired:
            assert conn.info.backend_pid != c.info.backend_pid
            assert conn.execute("SHOW transaction_isolation").fetchone() == (
                "read committed",
            )
            fired.append(seen[-1])
            c.execute("SET LOCAL lock_timeout = '5s'")
            change()
            c.commit()

    def admitting(self, run, reclaimed):
        seen.append(run.id)
        fire("locked", self.connection)
        return admit(self, run, reclaimed)

    def debiting(conn, host, units):
        ok = reserve(conn, host, units)
        if ok:
            fire("debited", conn)
        return ok

    patch.setattr(claim_gates.Gates, "admit", admitting)
    patch.setattr(slots, "reserve_resource_slots", debiting)
    return fired


@pytest.mark.parametrize("point", ["locked", "debited"])
@pytest.mark.parametrize("dead", [False, True])
def test_a_withdrawn_program_starts_nothing_and_the_neighbor_runs(
    node, store, monkeypatch, dead, point
):
    """The conditional program gates the claim without debiting a token."""
    _withdrawn(node, store, monkeypatch, dead, point, "coding")


@pytest.mark.parametrize("point", ["locked", "debited"])
@pytest.mark.parametrize("dead", [False, True])
def test_simulation_checks_the_program_before_debiting_the_neighbor(
    node, store, monkeypatch, dead, point
):
    """The conditional program gates the claim without debiting a token."""
    _withdrawn(node, store, monkeypatch, dead, point, "simulation")


def _withdrawn(node, store, monkeypatch, dead, point, role):
    c, holder = node
    handler, run_pass = caps._prepare(node, store, monkeypatch, role)
    caps._spec(
        monkeypatch,
        role,
        conditional_requires=lambda p: frozenset({TOKEN} if p.get("program") else ()),
    )
    store.sync_host_resource_slots(HOST, {**CAP, TOKEN: 1})
    bad, good = _put(c, {"program": True}, role), _put(c, {}, role)
    if dead:
        _expire(c, holder, bad)
    before = claim._get(c, bad)
    c.commit()
    try:
        with monkeypatch.context() as patch:
            fired = _hook(
                patch,
                c,
                point,
                lambda: store.sync_host_resource_slots(HOST, {TOKEN: 0}, conn=c),
            )
            assert run_pass()["claimed"] == 1
        assert fired == [bad]
        assert claim._get(c, bad) == before and not cases._holds(c, bad)
        handler.assert_called_once()
        assert handler.call_args.args[0].ref_id == good
        cases._owed(c, USED)
    finally:
        _close(c, bad, good)


@pytest.mark.parametrize("role", sorted(ROLES))
def test_no_budget_service_rechecks_tool_under_run_lock(node, store, monkeypatch, role):
    """No slot debit means the run lock is the last chance for a fresh read."""
    c, _ = node
    handler, run_pass = caps._prepare(node, store, monkeypatch, role)
    name, lane = ROLES[role]
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", name)
    caps._spec(monkeypatch, role, conditional_requires=lambda _: frozenset({TOKEN}))
    store.sync_host_resource_slots(HOST, {**CAP, TOKEN: 1})
    n, created = jobrun.put(
        c, name, lane, "writer", params={}, due_at=claim.PAST, thing=True
    )
    before = claim._get(c, n)
    assert created and not before.requires and not before.data
    c.commit()
    try:
        fired = _hook(
            monkeypatch,
            c,
            "locked",
            lambda: store.sync_host_resource_slots(HOST, {TOKEN: 0}, conn=c),
        )
        assert run_pass()["claimed"] == 0
        assert fired == [n]
        handler.assert_not_called()
        assert claim._get(c, n) == before and not cases._holds(c, n)
    finally:
        _close(c, n)


def _flip(store, c, fact, on):
    """Stage one check-only host fact on the peer connection."""
    if fact == "pressure":
        store.sync_soft_signal(HOST, "mem", 0 if on else 100, 100, conn=c)
    elif fact == "ages" and on:
        # The peer statement started after the claim transaction. A recheck
        # that still reads now() will accept the old offer at this boundary.
        assert (
            c.execute(
                "UPDATE host_heartbeat SET ts=statement_timestamp() - %s::interval WHERE host=%s",
                (f"{HOST_DARK_SILENCE_MIN} minutes", HOST),
            ).rowcount
            == 1
        )
    elif fact in {"dark", "ages"}:
        c.execute(
            "UPDATE host_heartbeat SET ts = now() - %s::interval WHERE host = %s",
            ("1 hour" if on else "0 seconds", HOST),
        )
    else:
        c.execute("DELETE FROM service_config WHERE service = %s", (PIN,))
        c.execute(
            "INSERT INTO service_config (service, host, prio) VALUES (%s, %s, 1)",
            (PIN, PEER if on else HOST),
        )


@pytest.mark.parametrize("point", ["locked", "debited"])
@pytest.mark.parametrize("dead", [False, True])
@pytest.mark.parametrize("fact", ["pressure", "dark", "ages", "pin"])
def test_a_host_fact_changed_after_the_snapshot_starts_nothing(
    node, store, monkeypatch, fact, dead, point
):
    """Pressure, a stale publication or a moved pin refuses. Restored, it runs."""
    _changed(node, store, monkeypatch, fact, dead, point, "coding")


@pytest.mark.parametrize("point", ["locked", "debited"])
@pytest.mark.parametrize("dead", [False, True])
@pytest.mark.parametrize("fact", ["pressure", "dark", "ages", "pin"])
def test_simulation_confirms_the_offer_after_the_last_slot_wait(
    node, store, monkeypatch, fact, dead, point
):
    """Pressure, a stale publication or a moved pin refuses. Restored, it runs."""
    _changed(node, store, monkeypatch, fact, dead, point, "simulation")


def _changed(node, store, monkeypatch, fact, dead, point, role):
    c, holder = node
    handler, run_pass = caps._prepare(node, store, monkeypatch, role)
    if fact == "pin":
        caps._spec(monkeypatch, role, service_pin=PIN)
    _flip(store, c, fact, on=False)
    n = _put(c, {}, role)
    if dead:
        _expire(c, holder, n)
    before = claim._get(c, n)
    c.commit()
    try:
        with monkeypatch.context() as patch:
            fired = _hook(patch, c, point, lambda: _flip(store, c, fact, on=True))
            assert run_pass()["claimed"] == 0
        assert fired == [n]
        handler.assert_not_called()
        assert claim._get(c, n) == before and not cases._holds(c, n)
        cases._owed(c)
        _flip(store, c, fact, on=False)
        c.commit()
        assert run_pass()["claimed"] == 1
        handler.assert_called_once()
        cases._owed(c, USED)
    finally:
        _close(c, n)


@pytest.mark.parametrize("dead", [False, True])
@pytest.mark.parametrize("guard", ["shrink", "withdraw", "superseded"])
def test_ledger_and_boot_changes_refuse_without_a_leaked_debit(
    node, store, monkeypatch, guard, dead
):
    """A changed capacity or boot must preserve outstanding work and its debit."""
    c, holder = node
    handler, run_pass = caps._prepare(node, store, monkeypatch, "coding")
    active = _put(c, {})
    grant = cases._one(c, "coding", active)  # an active debit on this host
    n = _put(c, {})
    if dead:
        _expire(c, holder, n)
    before = claim._get(c, n)
    c.commit()
    successor = jobrun.Holder(HOST, holder.process, f"{holder.boot}-next")
    changes = {
        "shrink": lambda: store.sync_host_capacity(HOST, {"mem_mb": 1500}, conn=c),
        "withdraw": lambda: store.sync_host_resource_slots(HOST, {"mem_mb": 0}, conn=c),
        "superseded": lambda: jobrun.holder_beat(c, successor),
    }
    left = {"shrink": 1500, "withdraw": 0, "superseded": CAP["mem_mb"]}[guard]
    try:
        with monkeypatch.context() as patch:
            fired = _hook(patch, c, "locked", changes[guard])
            assert run_pass()["claimed"] == 0
        assert fired == [n]
        handler.assert_not_called()
        assert claim._get(c, n) == before and not cases._holds(c, n)
        expected = {k: v - USED.get(k, 0) for k, v in CAP.items()}
        expected["mem_mb"] = left - USED["mem_mb"]
        assert {k: gates._free(c, k) for k in CAP} == expected
        assert len(cases._holds(c, active)) == len(USED)
        if guard == "superseded":
            assert not jobrun.owns(c, active, grant)  # the old boot cannot start it
            return
        store.sync_host_capacity(HOST, {"mem_mb": CAP["mem_mb"]})
        c.commit()
        assert run_pass()["claimed"] == 1
        handler.assert_called_once()
        cases._owed(c, USED, USED)
    finally:
        _close(c, active, n)
