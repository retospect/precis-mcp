"""A displaced boot's heartbeat tick must not rewrite what the replacement owns.

The fence, the host row, the capacity sync and the expired hold sweep are real
statements against the store database. Only host probes are simulated.
"""

from __future__ import annotations

import uuid

import pytest

from precis import jobapi, jobrun, liveness
from precis.store._resource_slots_ops import insert_slot_hold
from precis.testing import jobrun as fixtures
from precis.workers import heartbeat
from precis.workers.capability_probe import probe_host_resources

job_store_connection = fixtures.job_store_connection

PROCESS, LEAK = "node", "llm:claim-heartbeat"
VIEW = {"mem_mb": 4096, "cpu_milli": 2000}  # what this process measures
REPLACEMENT_VIEW = {"mem_mb": 8192, "cpu_milli": 4000}  # what the newer boot published
LOADS = (0.1, 0.1, 0.1)
HB, CAP = "precis.workers.heartbeat.", "precis.workers.capability_probe."
PROBES = {  # every host probe a tick runs, and the constant it reports here
    HB + "collect_loads": LOADS,
    HB + "collect_mem_used_pct": 10.0,
    HB + "collect_mem_free_mb": None,
    HB + "collect_vram_free_mb": None,
    HB + "collect_vram_free_cards_mb": None,
    HB + "collect_compressor_mb": None,
    HB + "read_temp_c": None,
    HB + "collect_top_cpu": [],
    HB + "collect_worker_units": {},
    HB + "collect_unit_memory": {},
    HB + "_probe_nas": {},
    HB + "_collect_containers": [],
    HB + "_admission_census": {},
    CAP + "probe_host_resources": {},
    CAP + "probe_soft_signals": {},
    CAP + "probe_host_capacity": VIEW,
    "precis.workers.serving_metrics.collect_serving_snapshot": {},
    "precis.workers.llm_serving.advertise_local_llm": None,
}


@pytest.fixture
def worker(job_store_connection, store, monkeypatch):
    """One installed worker identity on the run path with simulated host probes."""
    host = f"claim-hb-{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setenv("PRECIS_PROCESS", PROCESS)
    monkeypatch.setenv("PRECIS_HOST_NAME", host)
    monkeypatch.setattr(heartbeat, "_boot_id", None)
    monkeypatch.setattr(heartbeat, "_boot_process", None)
    boot = heartbeat.mint_boot_id(PROCESS)
    assert jobapi.on_run() and liveness.worker_identity() == (boot, PROCESS, host)
    for target, value in PROBES.items():
        monkeypatch.setattr(target, lambda *args, _value=value, **kwargs: _value)
    job_store_connection.commit()
    return host, boot


def _tick(store, monkeypatch, host):
    monkeypatch.setattr(heartbeat, "_last_beat_monotonic", None)
    return heartbeat.run_heartbeat_pass(store, host=host)


def _state(store, host):
    """Committed state a tick can write for this host, plus the fence row."""
    with store.pool.connection() as conn:
        return {
            "beat": conn.execute(
                "SELECT ts, meta FROM host_heartbeat WHERE host = %s", (host,)
            ).fetchone(),
            "slots": conn.execute(
                "SELECT resource, capacity, free FROM resource_slots "
                "WHERE host = %s ORDER BY resource",
                (host,),
            ).fetchall(),
            "holds": conn.execute(
                "SELECT id, resource, units FROM resource_slot_holds "
                "WHERE host = %s ORDER BY id",
                (host,),
            ).fetchall(),
            "boot": conn.execute(
                "SELECT boot FROM core.holder_seen WHERE host = %s AND process = %s",
                (host, PROCESS),
            ).fetchall(),
        }


def _leak(store, host):
    """An expired hold with one unit still debited, as a killed process leaves it."""
    store.sync_host_resource_slots(host, {LEAK: 2})
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE resource_slots SET free = 1 WHERE host = %s AND resource = %s",
            (host, LEAK),
        )
        conn.commit()
        with conn.transaction():
            from tests.slot_expiry import expire

            expire(conn, insert_slot_hold(conn, host, LEAK, 1, "t:1", 60.0))


def _replace(store, host):
    """Commit what a second process with the same names writes when it boots."""
    newer = jobrun.Holder(host, PROCESS, uuid.uuid4().hex)
    with store.pool.connection() as conn:
        assert jobrun.holder_beat(conn, newer)
        conn.commit()
    store.record_heartbeat(
        host,
        temp_c=None,
        load1=None,
        load5=None,
        load15=None,
        meta={"boot_ids": {PROCESS: newer.boot}},
    )
    store.sync_host_capacity(host, REPLACEMENT_VIEW)


@pytest.mark.parametrize("moment", ["before_tick", "during_probes", "during_capacity"])
def test_displaced_boot_tick_leaves_the_replacement_state_alone(
    worker, store, monkeypatch, moment
):
    """A tick displaced before or during its probes writes no heartbeat, slot, hold or boot change."""
    host, boot = worker
    first = _tick(store, monkeypatch, host)
    assert (first.ok, first.failed) == (1, 0)
    assert _state(store, host)["boot"] == [(boot,)]
    after_replacement: list[dict[str, object]] = []

    def displace():
        if not after_replacement:
            _replace(store, host)
            _leak(store, host)
            after_replacement.append(_state(store, host))
        return LOADS

    if moment == "before_tick":
        displace()
    elif moment == "during_probes":
        monkeypatch.setattr(heartbeat, "collect_loads", displace)
    else:

        def displaced_capacity():
            displace()
            return VIEW

        monkeypatch.setattr(CAP + "probe_host_capacity", displaced_capacity)
    _tick(store, monkeypatch, host)
    assert after_replacement, "the replacement boot never registered"
    assert _state(store, host) == after_replacement[0]


def test_current_boot_tick_advertises_publishes_and_sweeps(worker, store, monkeypatch):
    """The current boot publishes its identity and capacity and refunds an expired hold."""
    host, boot = worker
    _leak(store, host)
    result = _tick(store, monkeypatch, host)
    assert (result.ok, result.failed) == (1, 0)
    state = _state(store, host)
    assert state["boot"] == [(boot,)]
    assert state["beat"][1]["boot_ids"] == {PROCESS: boot}
    slots = {resource: (capacity, free) for resource, capacity, free in state["slots"]}
    assert {name: slots[name][0] for name in VIEW} == VIEW
    assert slots[LEAK] == (2, 2) and state["holds"] == []


@pytest.mark.parametrize("next_service", ["", "derive", "suspended"])
def test_switched_worker_retracts_a_tool_without_losing_a_debit(
    worker, store, monkeypatch, next_service
) -> None:
    """A running job retains its debit across a change of assignment."""
    from precis.workers import admission, capability_probe, job_types

    host, boot = worker
    token = "claude_bin"
    name = "test_named_coordinator"
    spec = job_types.JobTypeSpec(
        name=name,
        params_schema={"type": "object"},
        compatible_executors=frozenset({"coordinator"}),
        requires=frozenset({token}),
        description="Coordinator used by the heartbeat test",
        dispatch=lambda *args: None,
    )
    monkeypatch.setitem(job_types._REGISTRY, name, spec)
    monkeypatch.setattr(capability_probe, "probe_host_resources", probe_host_resources)
    for tool in capability_probe._PROBES:
        monkeypatch.setitem(capability_probe._PROBES, tool, lambda: 1)
    monkeypatch.delenv("PRECIS_INCLUDE_JOB_TYPES", raising=False)
    monkeypatch.delenv("PRECIS_SUSPENDED_JOB_TYPES", raising=False)
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", name)

    def publish():
        result = _tick(store, monkeypatch, host)
        assert (result.ok, result.failed) == (1, 0)
        state = _state(store, host)
        assert state["boot"] == [(boot,)]
        return [(n, free) for tool, n, free in state["slots"] if tool == token]

    assert publish() == [(1, 1)]
    demand = admission.Footprint(account={token: 1})
    with store.pool.connection() as conn, conn.transaction():
        receipt = admission.admit(conn, host, demand, "test:active", ttl_s=3600.0)
        assert receipt is not None
    if next_service == "suspended":
        monkeypatch.setenv("PRECIS_SUSPENDED_JOB_TYPES", name)
    else:
        monkeypatch.setenv("PRECIS_WORKER_SERVICES", next_service)
    assert publish() == [(0, -1)]
    assert token not in {slot.resource for slot in store.resource_slots_for_host(host)}
    with store.pool.connection() as conn:
        assert not admission.launch_fits(conn, host, demand)

    monkeypatch.delenv("PRECIS_SUSPENDED_JOB_TYPES", raising=False)
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", name)
    assert publish() == [(1, 0)]
    with store.pool.connection() as conn, conn.transaction():
        assert admission.release(conn, receipt) == 1
    assert publish() == [(1, 1)]
