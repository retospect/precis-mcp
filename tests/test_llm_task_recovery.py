"""Recover prompt jobs using the actual claim path on a disposable database."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from mcp_dispatch_pg import Content

from precis import jobrun
from precis.testing.db import connection_dsn
from precis.workers import capability_probe, job_types, llm_task, registry
from precis.workers.executors import job_inproc
from tests import test_llm_task as prompts
from tests import test_unified_worker_admission as cases

node = cases.node
configured = prompts.configured
job_store_connection = cases.job_store_connection
pytestmark = pytest.mark.db


@pytest.fixture
def model(node, store, configured, monkeypatch):
    _, holder = node
    spec = llm_task.spec()
    monkeypatch.setenv("PRECIS_NODE", holder.host)
    monkeypatch.setitem(job_types._PLUGIN_SPECS, spec.name, spec)
    # The admission fixture supplies a synthetic plugin catalogue. Populate
    # both the probe's enumeration and the claim path's lookup, even when
    # an earlier test in this process already finished plugin discovery.
    monkeypatch.setattr(registry, "_PLUGIN_ROWS_FINAL", True)
    monkeypatch.setattr(registry, "_PLUGIN_ROWS", (spec.service,))
    monkeypatch.setitem(registry.SERVICES_BY_NAME, spec.name, spec.service)
    catalogue = ["tiny"]
    attempts = []
    release = threading.Event()

    class Provider(BaseHTTPRequestHandler):
        def reply(self, body):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode("utf-8"))

        def do_GET(self):
            assert self.path == "/v1/models"
            self.reply({"data": [{"id": name} for name in catalogue]})

        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompt = request["messages"][0]["content"]
            attempts.append(prompt)
            if prompt == "withdraw":
                catalogue.clear()
                self.send_error(503)
                return
            if prompt == "stall":
                release.wait(10)
                return
            self.reply(prompts._reply().json())

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        monkeypatch.setenv("PRECIS_LLM_TASK_PORT", str(server.server_port))
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}
        )
        thread.start()
        try:
            _refresh(store)
            yield catalogue, attempts
        finally:
            release.set()
            server.shutdown()
            thread.join()


def _refresh(store):
    count = capability_probe.probe_host_resources()["llm_task"]
    store.sync_host_resource_slots(cases.HOST, {**cases.CAP, "llm_task": count})


def _queue(conn, prompt):
    task = Content(conn, actor="writer").put("todo", text="Review answer")
    number, created = jobrun.put(
        conn,
        "llm_task",
        "job_inproc",
        "writer",
        thing=True,
        parent=task.id,
        title="Arithmetic",
        params={"prompt": prompt},
    )
    assert created
    conn.commit()
    return number


def _finish(store, conn, number):
    assert job_inproc.run_job_inproc_pass(store) == {"claimed": 1, "ok": 1, "failed": 0}
    assert cases.claim._get(conn, number).state == "succeeded"
    assert not cases._holds(conn, number)
    assert cases.gates._free(conn, "llm_task") == 1
    assert job_inproc.run_job_inproc_pass(store)["claimed"] == 0


def _abandon():
    """Child process exits abruptly after committing its reservation."""
    import psycopg

    cases.heartbeat._boot_id = os.environ["TEST_BOOT"]
    cases.heartbeat._boot_process = "node"
    conn = psycopg.connect(sys.stdin.read())
    rows = cases._common.claim_executor_jobs(
        conn,
        executor="job_inproc",
        limit=1,
        node=cases.HOST,
        respect_reserve=True,
        reclaim_stale_running=True,
        check_job_type_requires=True,
        include_job_types=("llm_task",),
    )
    assert len(rows) == 1
    conn.commit()
    os._exit(23)


@pytest.mark.parametrize("restart", [True, False], ids=["new-boot", "lease-expiry"])
def test_crash_after_claim_recovers(node, store, model, monkeypatch, restart):
    conn, holder = node
    _, attempts = model
    number = _queue(conn, "recover")
    crashed = subprocess.run(
        [
            sys.executable,
            "-c",
            "from tests.test_llm_task_recovery import _abandon; _abandon()",
        ],
        input=connection_dsn(conn),
        encoding="utf-8",
        timeout=30,
        check=False,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(sys.path),
            "TEST_BOOT": holder.boot,
        },
    )
    assert crashed.returncode == 23
    abandoned = cases.claim._get(conn, number)
    assert abandoned.state == "running" and abandoned.claimed_by == holder
    assert abandoned.reserved and cases.gates._free(conn, "llm_task") == 0
    if restart:
        monkeypatch.setattr(cases.heartbeat, "_boot_id", None)
        boot = cases.heartbeat.mint_boot_id("node")
        cases.gates._advertise(conn, {}, meta={"boot_ids": {"node": boot}})
        cases.fixtures.seed_holder_beat(
            conn, jobrun.Holder(holder.host, holder.process, boot)
        )
    else:
        cases.fixtures.seed_run_fields(conn, number, lease_until=cases.claim.PAST)
    conn.commit()
    _finish(store, conn, number)
    assert attempts == ["recover"]
    assert not cases.state_runs.finish(conn, number, abandoned.claim, "failed")


def test_lost_model_withdraws_slot_until_catalogue_recovers(node, store, model):
    conn, _ = node
    catalogue, attempts = model
    assert cases.gates._free(conn, "llm_task") == 1
    catalogue.clear()
    _refresh(store)
    number = _queue(conn, "wait")
    assert job_inproc.run_job_inproc_pass(store)["claimed"] == 0
    assert cases.claim._get(conn, number).state == "queued"
    assert not attempts and not cases._holds(conn, number)
    catalogue.append("tiny")
    _refresh(store)
    _finish(store, conn, number)
    assert attempts == ["wait"]


@pytest.mark.parametrize("fault", ["stall", "withdraw"])
def test_failed_inference_returns_slot_to_next_prompt(
    node, store, model, monkeypatch, fault
):
    conn, _ = node
    catalogue, attempts = model
    post = httpx.post

    def short_read(*args, **kwargs):
        kwargs["timeout"] = httpx.Timeout(0.3, connect=3)
        return post(*args, **kwargs)

    monkeypatch.setattr(httpx, "post", short_read)
    number = _queue(conn, fault)
    assert job_inproc.run_job_inproc_pass(store) == {"claimed": 1, "ok": 0, "failed": 1}
    assert cases.claim._get(conn, number).state == "failed"
    assert not cases._holds(conn, number)
    assert cases.gates._free(conn, "llm_task") == 1
    next_job = _queue(conn, "next")
    if fault == "withdraw":
        _refresh(store)
        assert job_inproc.run_job_inproc_pass(store)["claimed"] == 0
        catalogue.append("tiny")
        _refresh(store)
    _finish(store, conn, next_job)
    assert attempts == [fault, "next"]
