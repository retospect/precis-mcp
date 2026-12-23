"""A named host runs only its provider through the real worker passes."""

from __future__ import annotations

from dataclasses import asdict, replace
from typing import Any

import pytest

from precis import jobrun
from precis.utils import job_footprint
from precis.workers import job_types, services
from precis.workers.admission import Footprint
from precis.workers.executors import _common, coordinator, job_inproc
from tests import test_unified_worker_admission as admission

node = admission.node
job_store_connection = admission.job_store_connection
pytestmark = [pytest.mark.db]

HOST, CODE, claim = admission.HOST, admission.CODE, admission.claim
SIBLING = admission.ROLES["coding"][0]  # installed by the fixture, never named
SELECTED, OFF, ABSENT = "synthetic_selected", "synthetic_off", "synthetic_absent"
TINY = Footprint(mem_mb=256, cpu_milli=250)  # three fit beside CODE
NO_FOOTPRINT = {"ru_maxrss_mb": None, "cpu_s": None}
RUNNERS = {
    "job_inproc": job_inproc.run_job_inproc_pass,
    "job_coordinator": coordinator.run_coordinator_pass,
}


def _put(conn: Any, name: str, lane: str, fp: Footprint) -> int:
    data = {"footprint_req": asdict(fp)}
    number, created = jobrun.put(
        conn, name, lane, "writer", params={}, data=data, due_at=claim.PAST, thing=True
    )
    assert created
    return number


def test_named_host_settles_only_its_provider(node, store, monkeypatch):
    """Only the selected provider settles. Earlier bystanders keep no debit."""
    c, holder = node
    seen: list[int] = []

    def dispatch(ctx: Any, spec: Any) -> None:
        seen.append(ctx.ref_id)
        # While it runs, the grant holds exactly CODE on this host.
        admission._check(c, holder, (ctx.ref_id, CODE))
        c.commit()
        ctx.append_chunk("job_summary", "selected provider ran")

    base = job_types.get_job_type(SIBLING)
    assert base is not None and base.requires == frozenset()
    assert base.conditional_requires is None and base.service_pin is None
    for spec in (
        replace(base, name=SELECTED, dispatch=dispatch),
        replace(base, name=OFF, compatible_executors=frozenset({"coordinator"})),
    ):
        monkeypatch.setitem(job_types._PLUGIN_SPECS, spec.name, spec)
    # The environment a named host starts with. PRECIS_NODE names this host.
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", f"{SELECTED},{OFF}")
    monkeypatch.setenv("PRECIS_NODE", HOST)
    for name in (
        "PRECIS_INCLUDE_JOB_TYPES",
        "PRECIS_SUSPENDED_JOB_TYPES",
        "PRECIS_JOB_INPROC_RELEASE_ONLY",
    ):
        monkeypatch.delenv(name, raising=False)
    # Restore process-wide state the passes write. Skip the local tool probe.
    for lane in ("job_inproc", "coordinator"):
        monkeypatch.setitem(_common._bg_share_ticks, lane, 0)
    monkeypatch.setattr(_common, "_UNINSTALLED_NOTED_AT", None)
    monkeypatch.setattr(job_inproc, "process_unclaimable_job_types", frozenset)
    monkeypatch.setattr(job_footprint, "take", lambda _: dict(NO_FOOTPRINT))
    assert _common.reserve_host() == HOST

    selection = services.selected()
    assert selection is not None and selection.jobs == {SELECTED, OFF}
    assert selection.passes == {"heartbeat", *RUNNERS}

    waiting = {  # queued before the selected job
        "uninstalled": _put(c, ABSENT, "job_inproc", TINY),
        "sibling": _put(c, SIBLING, "job_inproc", TINY),
        "switched_off": _put(c, OFF, "coordinator", TINY),
    }
    wanted = _put(c, SELECTED, "job_inproc", CODE)
    c.execute(
        "INSERT INTO service_config(host,service,prio) VALUES(%s,%s,0) "
        "ON CONFLICT(host,service) DO UPDATE SET prio=0",
        (HOST, OFF),
    )
    c.commit()

    first = {"job_inproc": (1, 1, 0), "job_coordinator": (0, 0, 0)}
    for rotation in (first, dict.fromkeys(RUNNERS, (0, 0, 0))):
        for name in sorted(RUNNERS):
            got = RUNNERS[name](store, limit=4)
            assert (got["claimed"], got["ok"], got["failed"]) == rotation[name], name

    assert seen == [wanted]
    done = claim._get(c, wanted)
    assert done.state == "succeeded" and done.claimed_by == holder
    assert done.reserved is None and done.finished_at is not None
    for why, number in waiting.items():
        run = claim._get(c, number)
        assert (run.state, run.claimed_by, run.reserved) == ("queued", None, None), why
    admission._check(c, holder)  # every debit and hold row was refunded
    c.commit()
