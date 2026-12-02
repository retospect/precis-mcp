"""gr647996 S7b — the live admitted-vs-running check.

The heartbeat census (:func:`precis.workers.heartbeat._admission_census`)
folds ``ps``/``docker`` output into over-threshold load, matches it to
live ``resource_slot_holds`` local holder pids / running-job handles and
container names / init-managed services, and publishes
``meta.unadmitted`` (+``beats``), ``admitted_
mem_mb``/``used_mem_mb`` and ``meta.footprint_drift`` on
``host_heartbeat``. Nursery's ``unadmitted-load`` fires only once an
entry has persisted two beats; ``footprint-drift`` covers host drift and
the ``job_footprint_summary`` p95/p50 spread.
"""

from __future__ import annotations

import platform
import socket
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from precis.store import Store
from precis.store._resource_slots_ops import insert_slot_hold
from precis.store.types import Tag
from precis.workers import capability_probe, nursery
from precis.workers import heartbeat as hb

pytestmark = pytest.mark.db


def _row(
    pid, pgid, ppid, *, rss_mb=0.0, cpu=0.0, age_s=120.0, comm="proc", owner="svc"
):
    return {
        "pid": pid,
        "pgid": pgid,
        "ppid": ppid,
        "rss_mb": rss_mb,
        "cpu": cpu,
        "age_s": age_s,
        "owner": owner,
        "comm": comm,
    }


def _stub_census_io(
    monkeypatch,
    *,
    rows=None,
    containers=None,
    container_pids=None,
    services=(),
    runs_dirs=None,
):
    """Fake the probe halves; DB reads stay real.

    ``services`` is the set of pids the init system vouches for — the
    ``_init_service`` verdict the declared-service test reads (anything
    else resolves False: definitively not a managed service).
    ``runs_dirs`` bounds the ``scripts/test --bg`` receipt scan
    (:func:`heartbeat._detached_test_run_pgids`) to test-owned dirs —
    the default ``()`` keeps a real ``/tmp/precis-test-runs`` from
    leaking into the census.
    """
    declared = set(services)
    real_run_pgids = hb._detached_test_run_pgids
    monkeypatch.setattr(hb, "_collect_process_rows", lambda: rows or [])
    monkeypatch.setattr(hb, "_collect_containers", lambda: containers or [])
    monkeypatch.setattr(
        hb, "_collect_container_pids", lambda: dict(container_pids or {})
    )
    monkeypatch.setattr(
        hb,
        "_detached_test_run_pgids",
        lambda by_pid, a_pgids, a_pids, _dirs=None: real_run_pgids(
            by_pid, a_pgids, a_pids, runs_dirs or ()
        ),
    )
    monkeypatch.setattr(hb, "_own_group_chain", lambda r: set())
    monkeypatch.setattr(hb, "_launchd_service_pids", lambda: set())
    monkeypatch.setattr(hb, "_init_service", lambda pid, launchd=None: pid in declared)
    monkeypatch.setattr(capability_probe, "_total_mem_mb", lambda: 8192)
    monkeypatch.setattr(capability_probe, "mem_used_pct", lambda: 50.0)


def _mint_running_job(
    store, host, *, handle=None, container=None, params=None, lease_host=None
):
    meta = {
        "executor": "ssh_node",
        "job_type": "fake",
        "lease_host": lease_host or host,
    }
    if handle:
        meta["compute_handle"] = handle
    if container:
        meta["container"] = container
    if params:
        meta["params"] = params
    ref = store.insert_ref(kind="job", slug=None, title="j", meta=meta)
    store.add_tag(ref.id, Tag.parse_strict("STATUS:running"), set_by="agent")
    return int(ref.id)


def _mint_hold(store, host, units, holder, *, holder_identity=None):
    store.sync_host_resource_slots(host, {"mem_mb": 65536})
    with store.pool.connection() as conn:
        with conn.transaction():
            insert_slot_hold(
                conn,
                host,
                "mem_mb",
                units,
                holder,
                3600.0,
                holder_identity=holder_identity,
            )


# ── parsers ──────────────────────────────────────────────────────────


def test_parse_etime_seconds_forms():
    assert hb._parse_etime_seconds("90") == 90.0  # GNU etimes
    assert hb._parse_etime_seconds("01:30") == 90.0  # mm:ss
    assert hb._parse_etime_seconds("01:02:03") == 3723.0  # hh:mm:ss
    assert hb._parse_etime_seconds("2-03:04:05") == 2 * 86400 + 3 * 3600 + 245
    assert hb._parse_etime_seconds("  00:00:10.5 ") == 10.5
    assert hb._parse_etime_seconds("") is None
    assert hb._parse_etime_seconds("garbage") is None
    assert hb._parse_etime_seconds("x-01:00") is None


def test_parse_container_mem_mb():
    assert hb._parse_container_mem_mb("123.4MiB / 8GiB") == 123.4
    assert hb._parse_container_mem_mb("1.5GiB / 8GiB") == 1536.0
    assert hb._parse_container_mem_mb("512KiB / 8GiB") == 0.5
    assert hb._parse_container_mem_mb("2TiB / 8GiB") == 2 * 1024 * 1024
    assert hb._parse_container_mem_mb("oops") is None


def test_top_mem_mb_parses_top_units() -> None:
    assert hb._top_mem_mb("611M") == 611.0
    assert hb._top_mem_mb("48G") == 49152.0
    assert hb._top_mem_mb("48G+") == 49152.0
    assert hb._top_mem_mb("611M-") == 611.0
    assert hb._top_mem_mb("95M+") == 95.0
    assert hb._top_mem_mb("1.5G") == 1536.0
    assert hb._top_mem_mb("8192K") == 8.0
    assert hb._top_mem_mb("0B") == 0.0
    assert hb._top_mem_mb("2T") == 2 * 1024 * 1024
    assert hb._top_mem_mb("garbage") is None
    assert hb._top_mem_mb("") is None


def test_darwin_footprint_parses_top_sample(monkeypatch: pytest.MonkeyPatch) -> None:
    top_out = "PID    MEM\n  101    48G+\n  202*   95M\nbad    xx\n"
    monkeypatch.setattr(hb.subprocess, "run", _fake_census_probe(top_stdout=top_out))
    assert hb._darwin_physical_footprint_mb() == {101: 49152.0, 202: 95.0}
    monkeypatch.setattr(
        hb.subprocess,
        "run",
        _fake_census_probe(top_rc=1),
    )
    assert hb._darwin_physical_footprint_mb() is None


_PS_CENSUS_OUT = (
    "  101   101     1 90177536  2.0 10:00   501 VirtualMachine\n"
    "  202   202     1   102400  0.5 05:00   501 python3.11\n"
)


def _fake_census_probe(
    *, top_rc: int | None = None, top_stdout: str = ""
) -> Callable[..., SimpleNamespace]:
    def run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        if argv[0] == "ps":
            return SimpleNamespace(returncode=0, stdout=_PS_CENSUS_OUT)
        assert argv == ["top", "-l", "1", "-stats", "pid,mem"]
        assert top_rc is not None or top_stdout, "unexpected top probe"
        return SimpleNamespace(returncode=top_rc or 0, stdout=top_stdout)

    return run


def _collect_rows_by_pid() -> dict[int, dict[str, Any]]:
    rows = hb._collect_process_rows()
    assert rows is not None
    return {r["pid"]: r for r in rows}


def test_collect_process_rows_darwin_uses_physical_footprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr816606: ``ps`` rss counts compressed pages uncompressed, so a
    compressed-memory VM reads ~1.8x its real hold; the census row must
    carry ``top``'s physical footprint instead."""
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    top_out = "PID    MEM\n  101    48G\n  202    95M\n"
    monkeypatch.setattr(hb.subprocess, "run", _fake_census_probe(top_stdout=top_out))
    rows = _collect_rows_by_pid()
    assert rows[101]["rss_mb"] == 49152.0  # ps rss said 88064 MiB
    assert rows[202]["rss_mb"] == 95.0


@pytest.mark.parametrize(("top_rc", "top_stdout"), [(1, ""), (0, "PID    MEM\n")])
def test_collect_process_rows_darwin_keeps_rss_without_footprint(
    monkeypatch: pytest.MonkeyPatch, top_rc: int, top_stdout: str
) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        hb.subprocess, "run", _fake_census_probe(top_rc=top_rc, top_stdout=top_stdout)
    )
    rows = _collect_rows_by_pid()
    assert rows[101]["rss_mb"] == 88064.0
    assert rows[202]["rss_mb"] == 100.0


def test_collect_process_rows_linux_uses_ps_rss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(hb.subprocess, "run", _fake_census_probe())
    rows = _collect_rows_by_pid()
    assert rows[101]["rss_mb"] == 88064.0
    assert rows[202]["rss_mb"] == 100.0


# ── process-group folding ─────────────────────────────────────────────


def test_process_groups_thresholds():
    rows = [
        # over RSS threshold → in
        _row(100, 100, 7, rss_mb=600.0),
        _row(101, 100, 100, rss_mb=50.0),
        # under everything → out
        _row(200, 200, 7, rss_mb=100.0, cpu=10.0),
        # cpu-heavy and old → in
        _row(300, 300, 7, rss_mb=10.0, cpu=60.0, age_s=120.0),
        # cpu-heavy but young → out
        _row(400, 400, 7, rss_mb=10.0, cpu=80.0, age_s=10.0),
        # leaderless group → in (its member roots feed the service test)
        _row(501, 500, 1, rss_mb=900.0),
        # pgid 1 (kernel/launchd domain) → out
        _row(1, 1, 0, rss_mb=9000.0),
    ]
    groups = {g["pgid"]: g for g in hb._process_groups(rows)}
    assert set(groups) == {100, 300, 500}
    assert groups[100]["rss_mb"] == 650.0
    assert groups[100]["leader_ppid"] == 7
    assert groups[300]["cpu"] == 60.0
    assert groups[500]["leader_ppid"] == 0
    assert groups[500]["members"] == {501: 1}


# ── census matching ───────────────────────────────────────────────────


def test_census_flags_unmatched_group(store, monkeypatch):
    host = "census-h1"
    _stub_census_io(
        monkeypatch,
        rows=[_row(900, 900, 7, rss_mb=900.0, comm="rogue")],
    )
    meta = hb._admission_census(store, host)
    assert meta["admitted_mem_mb"] == 0
    assert meta["used_mem_mb"] == 4096
    (e,) = meta["unadmitted"]
    assert e["key"] == "pgid:900" and e["pgid"] == 900
    assert e["beats"] == 1 and e["rss_mb"] == 900.0


def test_census_skips_managed_service_and_own_groups(store, monkeypatch):
    host = "census-h2"
    rows = [
        _row(910, 910, 1, rss_mb=900.0),  # init-managed daemon → skip
        _row(920, 920, 7, rss_mb=900.0),  # claimant's own group → skip
    ]
    _stub_census_io(monkeypatch, rows=rows, services={910})
    monkeypatch.setattr(hb, "_own_group_chain", lambda r: {920})
    meta = hb._admission_census(store, host)
    assert meta["unadmitted"] == []


def test_census_flags_reparented_workload(store, monkeypatch):
    """ppid == 1 alone declares nothing: an orphaned workload reparents
    to init exactly like a daemon, so without the init system's verdict
    it must face the admission match."""
    host = "census-h2b"
    _stub_census_io(
        monkeypatch,
        rows=[_row(905, 905, 1, rss_mb=900.0, comm="rogue")],
        services=(),  # launchd/systemd does not vouch for pid 905
    )
    meta = hb._admission_census(store, host)
    (e,) = meta["unadmitted"]
    assert e["key"] == "pgid:905" and e["comm"] == "rogue"


def test_census_flags_leaderless_orphan(store, monkeypatch):
    """A group whose leader was reaped still faces the match — an
    orphaned workload evades neither by losing its leader nor by its
    members reparenting to init without a service verdict."""
    host = "census-h2c"
    rows = [
        _row(1011, 1009, 1, rss_mb=800.0, comm="orphan"),
        _row(1012, 1009, 1011, rss_mb=200.0, comm="orphan"),
        # a second leaderless group whose root parent is a live pid
        _row(1021, 1019, 777, rss_mb=900.0, comm="stray"),
    ]
    _stub_census_io(monkeypatch, rows=rows, services=())
    meta = hb._admission_census(store, host)
    assert {e["key"] for e in meta["unadmitted"]} == {"pgid:1009", "pgid:1019"}


def test_census_skips_leaderless_service_tree(store, monkeypatch):
    """The leaderless exception is narrow: EVERY reparented root member
    must itself be an init-managed service pid. Inherited service cgroup
    membership alone does not qualify surviving children."""
    host = "census-h2d"
    rows = [
        _row(1011, 1009, 1, rss_mb=800.0),
        _row(1012, 1009, 1011, rss_mb=200.0),
    ]
    _stub_census_io(monkeypatch, rows=rows, services={1011})
    meta = hb._admission_census(store, host)
    assert meta["unadmitted"] == []


def test_census_matches_hold_pid(store, monkeypatch):
    host = "census-h3"
    _mint_hold(store, host, 2048, f"{host}:930")
    _stub_census_io(
        monkeypatch,
        rows=[_row(930, 930, 7, rss_mb=900.0), _row(931, 930, 930)],
    )
    meta = hb._admission_census(store, host)
    assert meta["unadmitted"] == []
    assert meta["admitted_mem_mb"] == 2048


def test_census_matches_running_job_handles(store, monkeypatch):
    host = "census-h4"
    _mint_running_job(store, host, handle={"pid": 940, "pgid": 940})
    _stub_census_io(
        monkeypatch,
        rows=[_row(940, 940, 7, rss_mb=900.0), _row(941, 940, 940)],
    )
    assert hb._admission_census(store, host)["unadmitted"] == []


def test_census_matches_named_job_child_group(store, monkeypatch):
    """gr822654: a synchronous job hold that names its child's process
    group — ``job:<id>:<pgid>[:<ttl_s>]``, the stamp land_slice's
    ``scripts/test`` verify run applies — admits the whole group, even
    leaderless (the match is on the group id, not a member pid)."""
    host = "census-h3b"
    _mint_hold(
        store,
        host,
        2048,
        "job:9901:955:1800",
        holder_identity=("boot-1", "proc", host),
    )
    _stub_census_io(
        monkeypatch,
        rows=[
            # leader 955 reaped: members survive in the named group
            _row(956, 955, 1, rss_mb=900.0, comm="pytest"),
        ],
    )
    meta = hb._admission_census(store, host)
    assert meta["unadmitted"] == []
    assert meta["admitted_mem_mb"] == 2048


def test_census_bare_job_holder_names_no_pid(store, monkeypatch):
    """gr822654: a bare ``job:<id>`` hold reserves capacity for a child
    not yet launched — its id is NOT a pid, so a process that happens to
    share the number keeps facing the match."""
    host = "census-h3c"
    _mint_hold(store, host, 2048, "job:930", holder_identity=("boot-1", "proc", host))
    _stub_census_io(
        monkeypatch,
        rows=[_row(930, 930, 7, rss_mb=900.0, comm="rogue")],
    )
    meta = hb._admission_census(store, host)
    assert meta["admitted_mem_mb"] == 2048  # the units still owe
    assert {e["key"] for e in meta["unadmitted"]} == {"pgid:930"}


def test_census_job_hold_ttl_field_is_not_a_pid(store, monkeypatch):
    """gr822654: ``job:<id>:<pgid>:<ttl_s>`` — the last field is the hold
    TTL; the named pgid in field two is what attributes."""
    host = "census-h3d"
    _mint_hold(
        store,
        host,
        2048,
        "job:9902:955:930",
        holder_identity=("boot-1", "proc", host),
    )
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(930, 930, 7, rss_mb=900.0, comm="rogue"),  # pid == ttl
            _row(956, 955, 1, rss_mb=800.0),  # leaderless named group
        ],
    )
    meta = hb._admission_census(store, host)
    assert {e["key"] for e in meta["unadmitted"]} == {"pgid:930"}


def test_census_named_job_child_without_holder_host(store, monkeypatch):
    """gr822654 review: ``admission.spawn`` stamps no worker identity on
    a job's holds — the detached child outlives the worker — and
    ``land_slice``'s verify ``hold`` stamps none on an unadvertised
    worker, so the row's ``holder_host`` is NULL. A job hold on this
    host's own slot row still names a child launched here (every
    job-hold site reserves on ``local_host()``): the group attributes
    and the units owe, exactly like an identity-stamped one."""
    host = "census-h3f"
    _mint_hold(store, host, 2048, "job:9904:955:1800")  # holder_host NULL
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(955, 955, 7),  # the named child (scripts/test)
            _row(960, 960, 955, rss_mb=900.0, comm="uv"),  # detached exec
        ],
    )
    meta = hb._admission_census(store, host)
    assert meta["unadmitted"] == []
    assert meta["admitted_mem_mb"] == 2048


def test_census_job_hold_stamped_remote_stays_remote(store, monkeypatch):
    """gr822654 review: the stamped ``holder_host`` still decides when
    present — a ``job:`` hold on this host's rows stamped to another
    host names a group that lives there, so a same-numbered local
    group keeps facing the match. The units still owe in the ledger."""
    host = "census-h3g"
    _mint_hold(
        store,
        host,
        2048,
        "job:9905:955:1800",
        holder_identity=("boot-1", "proc", "otherhost"),
    )
    _stub_census_io(
        monkeypatch,
        rows=[_row(956, 955, 1, rss_mb=900.0, comm="rogue")],
    )
    meta = hb._admission_census(store, host)
    assert meta["admitted_mem_mb"] == 2048
    assert {e["key"] for e in meta["unadmitted"]} == {"pgid:955"}


def test_census_admits_descendants_of_a_named_job_child(store, monkeypatch):
    """gr822654: a ``job:<id>:<pgid>`` hold's named child group is an
    admitted launch — a detached grandchild inside the run attributes
    through it, exactly like a job handle's group."""
    host = "census-h3e"
    _mint_hold(
        store,
        host,
        2048,
        "job:9903:955:1800",
        holder_identity=("boot-1", "proc", host),
    )
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(955, 955, 7),  # the named child (scripts/test)
            _row(960, 960, 955, rss_mb=900.0, comm="uv"),  # detached grandchild
        ],
    )
    meta = hb._admission_census(store, host)
    assert meta["unadmitted"] == []


def test_census_admits_descendant_groups_of_a_job_launch(store, monkeypatch):
    """gr822654: an agent CLI runs each tool command in its own process
    group — a fresh session, even — so a heavy ``bash``/``uv`` exec inside
    an admitted slice session shows a pgid no hold or handle names. Its
    ancestry climbs to a member of the launch's group, so the footprint is
    the session's. A grandchild group attributes through the child's."""
    host = "census-h4d"
    _mint_running_job(store, host, handle={"pid": 940, "pgid": 940})
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(940, 940, 7),  # the admitted session leader
            _row(941, 940, 940),  # the agent CLI, in-session
            _row(950, 950, 941, rss_mb=900.0, comm="bash"),  # exec group
            _row(951, 950, 950),
            _row(960, 960, 951, rss_mb=800.0, comm="uv"),  # grandchild group
        ],
    )
    meta = hb._admission_census(store, host)
    assert meta["unadmitted"] == []


def test_census_flags_detached_child_during_a_worker_hold(store, monkeypatch):
    """gr822654 review: a synchronous ``admission.hold`` names the
    worker's own pid (``host:<pid>``, dep_check's resolve step). The
    hold covers the group that pid sits in — where the held step's own
    children run — but never a DETACHED group the same worker spawned
    outside admission: crediting descent through a worker's own group
    would mask the unadmitted launches this census exists to flag."""
    host = "census-h4e"
    _mint_hold(store, host, 2048, f"{host}:930")
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(930, 930, 7),  # the holding worker
            _row(931, 930, 930),  # the held step, in the worker's group
            _row(955, 955, 931, rss_mb=900.0, comm="bash"),  # detached
        ],
    )
    meta = hb._admission_census(store, host)
    assert {e["key"] for e in meta["unadmitted"]} == {"pgid:955"}


def test_census_flags_descendant_of_an_unadmitted_group(store, monkeypatch):
    """Descent credits only an ADMITTED ancestor: an unadmitted parent's
    child groups face the match too — the flag does not stop at the
    first unadmitted boundary."""
    host = "census-h4f"
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(970, 970, 7, rss_mb=900.0, comm="rogue"),
            _row(971, 971, 970, rss_mb=800.0, comm="child"),
        ],
    )
    meta = hb._admission_census(store, host)
    assert {e["key"] for e in meta["unadmitted"]} == {"pgid:970", "pgid:971"}


def test_census_still_flags_detached_child_of_own_chain(store, monkeypatch):
    """Own ancestry is not admission: a detached process group the
    census's own worker spawns outside ``admission.spawn`` keeps facing
    the match — otherwise a worker's unadmitted launches would mask
    themselves (the exact gap this detector exists for)."""
    host = "census-h4g"
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(980, 980, 1, rss_mb=900.0),
            _row(981, 981, 980, rss_mb=800.0, comm="rogue"),
        ],
    )
    monkeypatch.setattr(hb, "_own_group_chain", lambda r: {980})
    meta = hb._admission_census(store, host)
    assert {e["key"] for e in meta["unadmitted"]} == {"pgid:981"}


def test_census_remote_holder_pid_stays_remote(store, monkeypatch):
    """A remote client's hold on this host's slots names no local pid —
    a same-numbered local pid must not hide unadmitted load. The units
    still count in the ledger this host owes."""
    host = "census-h4b"
    _mint_hold(store, host, 2048, "otherhost:930")
    _stub_census_io(
        monkeypatch,
        rows=[_row(930, 930, 7, rss_mb=900.0, comm="rogue")],
    )
    meta = hb._admission_census(store, host)
    assert meta["admitted_mem_mb"] == 2048  # this host's ledger owes it
    (e,) = meta["unadmitted"]
    assert e["key"] == "pgid:930"


def test_census_holder_host_column_decides(store, monkeypatch):
    """The stamped ``holder_host`` outranks the free-text ``host:pid``
    prefix both ways: a local prefix stamped remote stays remote, and a
    non-prefixed holder stamped local admits its pid."""
    host = "census-h4c"
    # holder text says "local", the stamped column says remote → remote
    _mint_hold(
        store,
        host,
        512,
        f"{host}:930",
        holder_identity=("boot-1", "proc", "otherhost"),
    )
    # holder text has no host prefix, the stamped column says local → local
    _mint_hold(
        store,
        host,
        512,
        "worker:931",
        holder_identity=("boot-2", "proc", host),
    )
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(930, 930, 7, rss_mb=900.0, comm="rogue"),
            _row(931, 931, 7, rss_mb=900.0, comm="admitted"),
        ],
    )
    meta = hb._admission_census(store, host)
    assert meta["admitted_mem_mb"] == 1024
    keys = {e["key"] for e in meta["unadmitted"]}
    assert keys == {"pgid:930"}


def test_census_builder_identity_shares_host_admissions(store, monkeypatch):
    """gr829137: a ``<host>-<user>`` builder identity's census reads the
    whole machine's admission ledger — the deploy identity's holds and
    running jobs are this machine's own admissions, not unadmitted load.
    The cohort reaches the deploy identity through the machine's own
    ``gethostname()``."""
    host = "maple"
    monkeypatch.setattr(socket, "gethostname", lambda: host)
    _mint_hold(store, host, 2048, f"{host}:930")
    _mint_running_job(store, host, handle={"pid": 940, "pgid": 940})
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(930, 930, 7, rss_mb=900.0, comm="deploy-worker"),
            _row(940, 940, 7, rss_mb=900.0, comm="job-proc"),
            _row(950, 950, 7, rss_mb=900.0, comm="rogue"),
        ],
    )
    meta = hb._admission_census(store, f"{host}-coder")
    assert {e["key"] for e in meta["unadmitted"]} == {"pgid:950"}
    assert meta["admitted_mem_mb"] == 2048


def test_census_deploy_identity_shares_builder_admissions(store, monkeypatch):
    """gr829137, the reverse direction: the deploy identity's census
    reads its ``<host>-<user>`` branch too — a sibling builder's holds
    and running slice build are admitted work."""
    host = "maple"
    builder = f"{host}-coder"
    _mint_hold(store, builder, 2048, f"{builder}:960")
    _mint_running_job(store, builder, handle={"pid": 970, "pgid": 970})
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(960, 960, 7, rss_mb=900.0, comm="builder-worker"),
            _row(970, 970, 7, rss_mb=900.0, comm="slice-build"),
            _row(980, 980, 7, rss_mb=900.0, comm="rogue"),
        ],
    )
    meta = hb._admission_census(store, host)
    assert {e["key"] for e in meta["unadmitted"]} == {"pgid:980"}
    assert meta["admitted_mem_mb"] == 2048


def test_census_remote_sibling_name_stays_remote(store, monkeypatch):
    """A ``<host>-<x>`` name is assumed a same-machine builder — the one
    accepted ambiguity of the naming convention — but a name outside the
    cohort entirely stays remote even on a cohort slot row."""
    host = "maple"
    _mint_hold(store, host, 2048, "otherhost:931")
    _stub_census_io(
        monkeypatch,
        rows=[_row(931, 931, 7, rss_mb=900.0, comm="rogue")],
    )
    meta = hb._admission_census(store, host)
    assert meta["admitted_mem_mb"] == 2048
    assert {e["key"] for e in meta["unadmitted"]} == {"pgid:931"}


def test_census_resident_covers_sibling_identities(store, monkeypatch):
    """gr829137: a resident declared once under the deploy identity
    covers the whole machine — the builder identity's census must not
    re-flag it (``census.resident.maple:…`` covering
    ``maple-coder``'s beat)."""
    host = "maple"
    monkeypatch.setattr(socket, "gethostname", lambda: host)
    vm = "com.apple.Virtualization.VirtualMachine"
    store.set_setting(hb.census_resident_key(host, "reto", vm), "{}")
    _stub_census_io(
        monkeypatch,
        rows=[_row(990, 990, 7, rss_mb=900.0, comm=vm, owner="reto")],
    )
    assert hb._admission_census(store, f"{host}-coder")["unadmitted"] == []


def test_census_builder_resident_covers_the_deploy_census(store, monkeypatch):
    """… and a resident declared under the builder identity covers the
    deploy identity's census (``maple-coder``'s key covering
    ``maple``'s beat through the ``<host>-%`` branch)."""
    host = "maple"
    vm = "com.apple.Virtualization.VirtualMachine"
    store.set_setting(hb.census_resident_key(f"{host}-coder", "*", vm), "{}")
    _stub_census_io(
        monkeypatch,
        rows=[_row(991, 991, 7, rss_mb=900.0, comm=vm, owner="reto")],
    )
    assert hb._admission_census(store, host)["unadmitted"] == []


def test_census_fqdn_hostname_reaches_short_identity(store, monkeypatch):
    """``gethostname()`` may answer an FQDN or ``.local`` name —
    ``maple.example.local`` still reaches the ``maple`` deploy
    identity's holds from a ``maple-coder`` census (gr829137 review)."""
    host = "maple"
    monkeypatch.setattr(socket, "gethostname", lambda: f"{host}.example.local")
    _mint_hold(store, host, 2048, f"{host}:930")
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(930, 930, 7, rss_mb=900.0, comm="deploy-worker"),
            _row(950, 950, 7, rss_mb=900.0, comm="rogue"),
        ],
    )
    meta = hb._admission_census(store, f"{host}-coder")
    assert {e["key"] for e in meta["unadmitted"]} == {"pgid:950"}
    assert meta["admitted_mem_mb"] == 2048


def test_census_service_holder_name_keeps_inner_colons(store, monkeypatch):
    """A ``<host>:worker-service:<name>:<pid>`` holder parses its service
    name by dropping the trailing pid field, so a ``:`` inside the name
    survives the split (gr829137 review)."""
    host = "maple"
    _mint_hold(store, host, 2048, f"{host}:worker-service:we:ird:931")
    _stub_census_io(
        monkeypatch,
        rows=[_row(931, 931, 7, rss_mb=900.0, comm="svc")],
    )
    meta = hb._admission_census(store, host)
    assert meta["unadmitted"] == []
    assert [s["name"] for s in meta["worker_services"]] == ["we:ird"]


def test_census_matches_job_container_and_flags_strays(store, monkeypatch):
    host = "census-h5"
    _mint_running_job(store, host, container="precis-job-1")
    containers = [
        {
            "name": "precis-job-1",
            "project": "",
            "oneoff": False,
            "rss_mb": 600.0,
            "cpu": 10.0,
            "comm": "img",
        },
        {
            "name": "stack-db-1",
            "project": "stack",
            "oneoff": False,
            "rss_mb": 600.0,
            "cpu": 10.0,
            "comm": "pg",
        },  # compose service
        {
            "name": "stray",
            "project": "stack",
            "oneoff": True,
            "rss_mb": 600.0,
            "cpu": 10.0,
            "comm": "img",
        },  # compose run
        {
            "name": "oneshot",
            "project": "",
            "oneoff": False,
            "rss_mb": 600.0,
            "cpu": 10.0,
            "comm": "img",
        },  # docker run
    ]
    _stub_census_io(monkeypatch, containers=containers)
    meta = hb._admission_census(store, host)
    keys = {e["key"] for e in meta["unadmitted"]}
    assert keys == {"container:stray", "container:oneshot"}


def test_census_container_attributed_by_hold_pid(store, monkeypatch):
    """A live hold whose holder pid lives inside the container (Linux
    host-side pids) attributes it — an admitted container needs no
    ``meta.container`` row."""
    host = "census-h5b"
    _mint_hold(store, host, 2048, f"{host}:4242")
    _stub_census_io(
        monkeypatch,
        containers=[
            {
                "name": "admitted-box",
                "project": "",
                "oneoff": False,
                "rss_mb": 600.0,
                "cpu": 10.0,
                "comm": "img",
            }
        ],
        container_pids={4242: "admitted-box"},
    )
    assert hb._admission_census(store, host)["unadmitted"] == []


def test_census_container_attributed_by_job_handle(store, monkeypatch):
    """A running job's ``compute_handle`` pid inside the container also
    attributes it."""
    host = "census-h5c"
    _mint_running_job(store, host, handle={"pid": 4243})
    _stub_census_io(
        monkeypatch,
        containers=[
            {
                "name": "job-box",
                "project": "",
                "oneoff": False,
                "rss_mb": 600.0,
                "cpu": 10.0,
                "comm": "img",
            }
        ],
        container_pids={4243: "job-box"},
    )
    assert hb._admission_census(store, host)["unadmitted"] == []


def test_census_container_attributed_by_job_name(store, monkeypatch):
    """``sandbox-<job_ref_id>`` (claude_docker's ``container_name``) names
    the job row itself — resolves to its running job even when
    ``meta.container`` was never written (and on every non-Linux host,
    where no host-side pid exists)."""
    host = "census-h5d"
    ref_id = _mint_running_job(store, host)  # no handle, no container meta
    _stub_census_io(
        monkeypatch,
        containers=[
            {
                "name": f"sandbox-{ref_id}",
                "project": "",
                "oneoff": False,
                "rss_mb": 600.0,
                "cpu": 10.0,
                "comm": "img",
            },
            {
                "name": "stack-db-1",  # numeric suffix, not a job name
                "project": "",
                "oneoff": False,
                "rss_mb": 600.0,
                "cpu": 10.0,
                "comm": "img",
            },
        ],
    )
    meta = hb._admission_census(store, host)
    assert {e["key"] for e in meta["unadmitted"]} == {"container:stack-db-1"}


def test_census_container_attributed_by_subject_ref(store, monkeypatch):
    """The compute launchers name their container after the *subject*
    ref, never the job (gr657246 review — matching ``precis-job-<id>``
    against job ref_ids missed every legitimate GPAW container):
    ``precis-job-<structure_ref_id>`` (struct_relax),
    ``precis-route``/``precis-normalize-<route_ref_id>`` (retrosynth),
    ``precis-fold-<protein_ref_id>`` (alphafold). The census resolves the
    suffix through the running job's ``meta.params`` — and no further:
    a ``precis-job-<job_ref_id>`` coincidence is NOT an admission."""
    host = "census-h5s"
    # Subject ids live at 2**31+: past every ref_id a serial column mints,
    # so a subject number can never coincide with a job ref by accident.
    sid, rid, pid_ = 2**31 + 1, 2**31 + 2, 2**31 + 3
    relax = _mint_running_job(
        store, host, params={"structure_ref_id": sid, "target_node": host}
    )
    _mint_running_job(store, host, params={"route_ref_id": rid, "target_node": host})
    _mint_running_job(store, host, params={"protein_ref_id": pid_, "target_node": host})
    box = {
        "project": "",
        "oneoff": False,
        "rss_mb": 600.0,
        "cpu": 10.0,
        "comm": "img",
    }
    _stub_census_io(
        monkeypatch,
        containers=[
            {"name": f"precis-job-{sid}", **box},
            {"name": f"precis-route-{rid}", **box},
            {"name": f"precis-normalize-{rid}", **box},
            {"name": f"precis-fold-{pid_}", **box},
            # relax's own ref_id as a structure id — never minted; the
            # name's number must not adopt it as this job's container.
            {"name": f"precis-job-{relax}", **box},
        ],
    )
    meta = hb._admission_census(store, host)
    assert {e["key"] for e in meta["unadmitted"]} == {f"container:precis-job-{relax}"}


def test_census_container_member_group_defers(store, monkeypatch):
    """On Linux a group containing any container member pid defers to the
    container's own entry — the workload is judged once, by name."""
    host = "census-h5e"
    _stub_census_io(
        monkeypatch,
        rows=[_row(4242, 4242, 7, rss_mb=900.0, comm="rogue-in-box")],
        containers=[
            {
                "name": "some-box",
                "project": "",
                "oneoff": False,
                "rss_mb": 600.0,
                "cpu": 10.0,
                "comm": "img",
            }
        ],
        container_pids={4242: "some-box"},
    )
    meta = hb._admission_census(store, host)
    (e,) = meta["unadmitted"]
    assert e["key"] == "container:some-box"


def test_census_container_below_threshold_not_flagged(store, monkeypatch):
    """Documented thresholds: 512 MiB or 50% CPU; unavailable stats read 0."""
    host = "census-h5t"
    box = {"project": "", "oneoff": False, "comm": "img"}
    _stub_census_io(
        monkeypatch,
        containers=[
            {"name": "small", "rss_mb": 500.0, "cpu": 10.0, **box},
            {"name": "nostats", "rss_mb": 0.0, "cpu": 0.0, **box},
            {"name": "hot", "rss_mb": 10.0, "cpu": 80.0, **box},
        ],
    )
    meta = hb._admission_census(store, host)
    assert {e["key"] for e in meta["unadmitted"]} == {"container:hot"}


def test_census_container_matches_on_execution_host(store, monkeypatch):
    """Claimed on ``claimer`` but launched on ``target_node``: the
    container is admitted on the target, never flagged-or-matched on the
    claimant; the claimant's pid handle stays on the claimant."""
    target, claimer = "census-tgt", "census-clm"
    sid = 2**31 + 9
    _mint_running_job(
        store,
        target,
        lease_host=claimer,
        params={"structure_ref_id": sid, "target_node": target},
        handle={"pgid": 4321},
    )
    box = {"project": "", "oneoff": False, "rss_mb": 600.0, "cpu": 10.0, "comm": "i"}
    _stub_census_io(monkeypatch, containers=[{"name": f"precis-job-{sid}", **box}])
    assert hb._admission_census(store, target)["unadmitted"] == []
    # the claimant has no such container; a same-numbered pgid there is
    # not the job's (the pid was minted on the claimant, i.e. here).
    _stub_census_io(monkeypatch, rows=[_row(4321, 4321, 7, rss_mb=900.0, comm="x")])
    assert hb._admission_census(store, target)["unadmitted"][0]["key"] == "pgid:4321"
    assert hb._admission_census(store, claimer)["unadmitted"] == []


def test_census_stale_prior_snapshot_restarts_beats(store, monkeypatch):
    host = "census-h7s"
    _stub_census_io(monkeypatch, rows=[_row(961, 961, 7, rss_mb=900.0, comm="rogue")])
    first = hb._admission_census(store, host)
    store.record_heartbeat(host, meta=first)
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE host_heartbeat SET ts = now() - interval '1 hour' WHERE host = %s",
            (host,),
        )
    assert hb._admission_census(store, host)["unadmitted"][0]["beats"] == 1


def test_census_exempt_env(store, monkeypatch):
    host = "census-h6"
    monkeypatch.setenv("PRECIS_CENSUS_EXEMPT", "^llm-")
    monkeypatch.setattr(hb, "_census_exempt_loaded", False)
    _stub_census_io(
        monkeypatch,
        rows=[_row(950, 950, 7, rss_mb=900.0, comm="llm-server")],
    )
    meta = hb._admission_census(store, host)
    assert meta["unadmitted"] == []


def test_census_resident_setting_matches_owner_and_name(store, monkeypatch):
    host = "census-h6b.local"  # dotted: the key split must not eat it
    vm = "com.apple.Virtualization.VirtualMachine"
    rows = [
        _row(951, 951, 7, rss_mb=900.0, comm=vm, owner="reto"),
        _row(952, 952, 7, rss_mb=800.0, comm=vm, owner="deploy"),
    ]
    store.set_setting(hb.census_resident_key(host, "reto", vm), "{}")
    # another host's declaration must not apply here — the shorter host
    # "census-h6b" shares our host's prefix, so the ':' terminator is what
    # keeps its residents out of our LIKE scan
    store.set_setting(hb.census_resident_key("census-h6b", "deploy", vm), "{}")
    _stub_census_io(monkeypatch, rows=rows)
    meta = hb._admission_census(store, host)
    assert [e["pgid"] for e in meta["unadmitted"]] == [952]


def test_census_resident_wildcard_owner_exempts_container(store, monkeypatch):
    host = "census-h6c"
    store.set_setting(hb.census_resident_key(host, "*", "sglang"), "{}")
    _stub_census_io(
        monkeypatch,
        containers=[
            {
                "name": "sglang",
                "comm": "sglang",
                "rss_mb": 3900.0,
                "cpu": 0.0,
                "oneoff": True,
                "project": "",
            }
        ],
    )
    assert hb._admission_census(store, host)["unadmitted"] == []


def test_census_two_beat_tracking(store, monkeypatch):
    host = "census-h7"
    _stub_census_io(
        monkeypatch,
        rows=[_row(960, 960, 7, rss_mb=900.0, comm="rogue")],
    )
    first = hb._admission_census(store, host)
    assert first["unadmitted"][0]["beats"] == 1
    store.record_heartbeat(host, meta=first)
    second = hb._admission_census(store, host)
    assert second["unadmitted"][0]["beats"] == 2
    store.record_heartbeat(host, meta=second)
    third = hb._admission_census(store, host)
    assert third["unadmitted"][0]["beats"] == 3


def test_census_footprint_drift(store, monkeypatch):
    host = "census-h8"
    _mint_hold(store, host, 512, f"{host}:970")
    _stub_census_io(
        monkeypatch,
        rows=[_row(970, 970, 7, rss_mb=900.0)],  # 900 > 512 * 1.25
    )
    meta = hb._admission_census(store, host)
    (d,) = meta["footprint_drift"]
    assert d["admitted_mb"] == 512 and d["measured_mb"] == 900.0
    # within margin → no drift
    _stub_census_io(
        monkeypatch,
        rows=[_row(970, 970, 7, rss_mb=600.0)],
    )
    meta = hb._admission_census(store, host)
    assert "footprint_drift" not in meta


def test_census_drift_on_a_named_job_child_group(store, monkeypatch):
    """gr822654 review: a group covered only by a ``job:<id>:<pgid>``
    hold still gets footprint-drift accounting — the budget matches on
    the group id, so drift measures even after the group leader exits
    (a member-pid match would drop the budget the moment the leader
    reaped, exactly when the surviving children could run hot)."""
    host = "census-h8b"
    _mint_hold(
        store,
        host,
        512,
        "job:9906:955:1800",
        holder_identity=("boot-1", "proc", host),
    )
    _stub_census_io(
        monkeypatch,
        # leader 955 reaped; the surviving member holds the group's id
        rows=[_row(956, 955, 1, rss_mb=900.0)],  # 900 > 512 * 1.25
    )
    meta = hb._admission_census(store, host)
    assert meta["unadmitted"] == []  # the named hold admits the group
    (d,) = meta["footprint_drift"]
    assert d["key"] == "pgid:955"
    assert d["admitted_mb"] == 512 and d["measured_mb"] == 900.0
    # within margin → no drift
    _stub_census_io(
        monkeypatch,
        rows=[_row(956, 955, 1, rss_mb=600.0)],
    )
    meta = hb._admission_census(store, host)
    assert "footprint_drift" not in meta


def test_census_drift_counts_a_descendant_group(store, monkeypatch):
    """gr822654 review: descent credits a detached child group to the
    launch, but the launch's hold still OWNS that memory — a named group
    under the drift margin whose detached descendant runs hot must not
    slip between unadmitted-load and footprint-drift. The named group is
    under the census threshold here, so the hold's drift seat only exists
    because hold-covered groups join the census list by inclusion."""
    host = "census-h8c"
    _mint_hold(
        store,
        host,
        512,
        "job:9907:955:1800",
        holder_identity=("boot-1", "proc", host),
    )
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(955, 955, 7, rss_mb=400.0, comm="test"),  # named child
            _row(960, 960, 955, rss_mb=900.0, comm="uv"),  # detached descendant
        ],
    )
    meta = hb._admission_census(store, host)
    assert meta["unadmitted"] == []  # the descendant is credited, not a gap
    (d,) = meta["footprint_drift"]
    assert d["key"] == "pgid:955"
    assert d["admitted_mb"] == 512
    assert d["measured_mb"] == 1300.0  # 400 + the descendant's 900
    # descendant + group within margin → no drift
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(955, 955, 7, rss_mb=400.0, comm="test"),
            _row(960, 960, 955, rss_mb=200.0, comm="uv"),
        ],
    )
    meta = hb._admission_census(store, host)
    assert meta["unadmitted"] == []
    assert "footprint_drift" not in meta


def test_census_drift_charges_every_descendant_group(store, monkeypatch):
    """gr822654 review: the drift charge is the SUM of every descendant
    group attributed to the hold — not only groups that individually
    pass the census threshold. A 400 MiB launch with two low-CPU 200 MiB
    descendant groups measures 800 MiB against the 512 MiB hold and
    emits drift; measuring only the over-threshold launch would read as
    under-margin."""
    host = "census-h8d"
    _mint_hold(
        store,
        host,
        512,
        "job:9908:955:1800",
        holder_identity=("boot-1", "proc", host),
    )
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(955, 955, 7, rss_mb=400.0, comm="test"),  # named child
            _row(960, 960, 955, rss_mb=200.0, comm="uv"),  # detached exec
            _row(961, 961, 960, rss_mb=200.0, comm="bash"),  # grandchild
        ],
    )
    meta = hb._admission_census(store, host)
    assert meta["unadmitted"] == []
    (d,) = meta["footprint_drift"]
    assert d["key"] == "pgid:955"
    assert d["admitted_mb"] == 512
    assert d["measured_mb"] == 800.0  # 400 + 200 + 200 — not 400


def test_census_admits_a_detached_test_run_receipt_under_a_held_job(
    store, monkeypatch, tmp_path
):
    """gr822654 review: a ``scripts/test --bg`` run reparents to init by
    design — the forked supervisor ``setsid``s and the helper exits — so
    no ancestry reaches the admitted session that launched it. The run's
    ``precis-test-runs/<run id>.pid`` receipt is its tracker, and the
    tracked group is admitted when a live reservation keys it — here a
    ``job:<id>:<pgid>`` hold naming the supervisor's session group."""
    host = "census-h10"
    _mint_hold(
        store,
        host,
        2048,
        "job:9910:700:1800",
        holder_identity=("boot-1", "proc", host),
    )
    runs = tmp_path / "precis-test-runs"
    runs.mkdir()
    (runs / "run-1.pid").write_text("701 700\n", encoding="utf-8")
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(700, 700, 1, comm="python3"),  # detached supervisor
            _row(701, 700, 700, comm="test"),  # scripts/test
            _row(702, 700, 701, rss_mb=900.0, comm="uv"),
        ],
        runs_dirs=[runs],
    )
    meta = hb._admission_census(store, host)
    assert meta["unadmitted"] == []


def test_census_flags_an_unreserved_detached_test_run_receipt(
    store, monkeypatch, tmp_path
):
    """gr822654 review: the same receipt with an empty admission ledger
    admits nothing — a tracker is not an admission, so a ``--bg`` run
    launched outside any admitted job stays visible to
    ``unadmitted-load``."""
    runs = tmp_path / "precis-test-runs"
    runs.mkdir()
    (runs / "run-1.pid").write_text("701 700\n", encoding="utf-8")
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(700, 700, 1, comm="python3"),
            _row(701, 700, 700, comm="test"),
            _row(702, 700, 701, rss_mb=900.0, comm="uv"),
        ],
        runs_dirs=[runs],
    )
    meta = hb._admission_census(store, "census-h10u")
    assert {e["key"] for e in meta["unadmitted"]} == {"pgid:700"}


def test_census_admits_a_receipt_run_pid_under_a_pid_hold(store, monkeypatch, tmp_path):
    """gr822654 review: the pid arm of the reservation — a live hold
    naming the receipt's recorded run pid keys the run's group the same
    way a named job child group does."""
    host = "census-h10p"
    _mint_hold(store, host, 2048, f"{host}:701")
    runs = tmp_path / "precis-test-runs"
    runs.mkdir()
    (runs / "run-1.pid").write_text("701 700\n", encoding="utf-8")
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(700, 700, 1, comm="python3"),
            _row(701, 700, 700, comm="test"),
            _row(702, 700, 701, rss_mb=900.0, comm="uv"),
        ],
        runs_dirs=[runs],
    )
    meta = hb._admission_census(store, host)
    assert meta["unadmitted"] == []


def test_census_admits_a_test_run_after_the_supervisor_exits(
    store, monkeypatch, tmp_path
):
    """A killed supervisor leaves the run leading its group on; the
    receipt's recorded run pid (``test``) still vouches for it — under
    the same live reservation."""
    host = "census-h10b"
    _mint_hold(
        store,
        host,
        2048,
        "job:9911:700:1800",
        holder_identity=("boot-1", "proc", host),
    )
    runs = tmp_path / "precis-test-runs"
    runs.mkdir()
    (runs / "run-2.pid").write_text("701 700\n", encoding="utf-8")
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(701, 700, 1, comm="test"),  # supervisor gone
            _row(702, 700, 701, rss_mb=900.0, comm="uv"),
        ],
        runs_dirs=[runs],
    )
    meta = hb._admission_census(store, host)
    assert meta["unadmitted"] == []


def test_census_flags_a_test_run_receipt_after_exit(store, monkeypatch, tmp_path):
    """The ``.exit`` receipt ends the claim: a group still over threshold
    once the run reported itself done faces the match — a wedged
    leftover, not a supported run."""
    runs = tmp_path / "precis-test-runs"
    runs.mkdir()
    (runs / "run-3.pid").write_text("701 700\n", encoding="utf-8")
    (runs / "run-3.exit").write_text("0\n", encoding="utf-8")
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(700, 700, 1, comm="python3"),
            _row(702, 700, 700, rss_mb=900.0, comm="uv"),
        ],
        runs_dirs=[runs],
    )
    meta = hb._admission_census(store, "census-h10c")
    assert {e["key"] for e in meta["unadmitted"]} == {"pgid:700"}


def test_census_flags_a_recycled_pgid_on_a_stale_receipt(store, monkeypatch, tmp_path):
    """A receipt whose recorded pids are all dead is stale: an unrelated
    live group that happens to carry the recorded pgid number keeps
    facing the match — the claim binds to the supervisor or run ROW, not
    the bare number (the same pid-reuse rule the ``job:<id>`` parse
    holds)."""
    runs = tmp_path / "precis-test-runs"
    runs.mkdir()
    (runs / "run-4.pid").write_text("701 700\n", encoding="utf-8")
    _stub_census_io(
        monkeypatch,
        # neither 700 nor 701 is alive; the group leader is someone else
        rows=[_row(703, 700, 1, rss_mb=900.0, comm="rogue")],
        runs_dirs=[runs],
    )
    meta = hb._admission_census(store, "census-h10d")
    assert {e["key"] for e in meta["unadmitted"]} == {"pgid:700"}


def test_census_skips_a_binary_run_receipt(
    store: Store, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """gr822654 review: an invalid-UTF-8 ``.pid`` receipt raised
    ``UnicodeDecodeError`` — a ``ValueError``, outside the ``OSError``
    handler — and the whole beat's census went missing. The scan skips a
    receipt it cannot read, keeps reading the rest, and the beat still
    reports: the live receipt below still admits its run and the rogue
    group still flags."""
    host = "census-h10x"
    _mint_hold(store, host, 2048, f"{host}:701")
    runs = tmp_path / "precis-test-runs"
    runs.mkdir()
    (runs / "binary.pid").write_bytes(b"\xff\xfe\x00\x01binary")
    (runs / "valid.pid").write_text("701 700\n", encoding="utf-8")
    monkeypatch.setattr(hb.os, "listdir", lambda _: ["binary.pid", "valid.pid"])
    _stub_census_io(
        monkeypatch,
        rows=[
            _row(700, 700, 1, comm="python3"),  # live supervisor
            _row(702, 700, 700, rss_mb=900.0, comm="uv"),  # the held run
            _row(703, 703, 1, rss_mb=900.0, comm="rogue"),  # unadmitted
        ],
        runs_dirs=[runs],
    )
    meta = hb._admission_census(store, host)
    assert {e["key"] for e in meta["unadmitted"]} == {"pgid:703"}


def test_census_ps_failure_writes_nothing(store, monkeypatch):
    monkeypatch.setattr(hb, "_collect_process_rows", lambda: None)
    assert hb._admission_census(store, "census-h9") == {}


# ── nursery: unadmitted-load ──────────────────────────────────────────


def _beat_unadmitted(store, host, entries):
    store.record_heartbeat(host, meta={"unadmitted": entries})


def test_unadmitted_load_fires_on_second_beat(store):
    one = [{"key": "pgid:1", "comm": "a", "rss_mb": 800, "cpu": 0, "beats": 1}]
    two = [{"key": "pgid:1", "comm": "a", "rss_mb": 800, "cpu": 0, "beats": 2}]
    _beat_unadmitted(store, "nur-h1", one)
    assert nursery._detect_unadmitted_load(store) == []
    _beat_unadmitted(store, "nur-h1", two)
    out = nursery._detect_unadmitted_load(store)
    (s,) = [s for s in out if s.fingerprint_key == "unadmitted-load:nur-h1"]
    assert s.category == "unadmitted-load" and "nur-h1" in s.title


def test_unadmitted_load_detail_names_container_and_resident_key(store):
    """gr824464: an image-only alert left the operator unable to say which
    container to stop or declare; the detail names it and its key."""
    entries = [
        {
            "key": "container:pg-scratch",
            "comm": "pgvector/pgvector:pg17",
            "rss_mb": 880.1,
            "cpu": 0.0,
            "beats": 3,
            "container": "pg-scratch",
        },
        {
            "key": "pgid:42",
            "comm": "python3",
            "rss_mb": 600,
            "cpu": 0,
            "beats": 2,
            "pgid": 42,
        },
    ]
    _beat_unadmitted(store, "nur-h3", entries)
    out = nursery._detect_unadmitted_load(store)
    (s,) = [s for s in out if s.fingerprint_key == "unadmitted-load:nur-h3"]
    assert "container pg-scratch (pgvector/pgvector:pg17) mem=880.1MB" in s.detail
    assert "python3 (pgid 42) mem=600MB" in s.detail
    assert "census.resident.nur-h3:*:pg-scratch" in s.detail


def test_unadmitted_load_ignores_stale_rows(store):
    entries = [{"key": "pgid:1", "comm": "a", "rss_mb": 800, "cpu": 0, "beats": 5}]
    _beat_unadmitted(store, "nur-h2", entries)
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE host_heartbeat SET ts = now() - interval '30 minutes' "
            "WHERE host = 'nur-h2'"
        )
    out = nursery._detect_unadmitted_load(store)
    assert not [s for s in out if "nur-h2" in (s.fingerprint_key or "")]


# ── nursery: footprint-drift ──────────────────────────────────────────


def test_footprint_drift_host_arm(store, monkeypatch):
    monkeypatch.setattr(store, "job_footprint_summary", lambda days=None: [])
    store.record_heartbeat(
        "nur-h3",
        meta={
            "footprint_drift": [
                {"key": "pgid:1", "comm": "x", "admitted_mb": 100, "measured_mb": 500.0}
            ]
        },
    )
    out = nursery._detect_footprint_drift(store)
    (s,) = [s for s in out if s.fingerprint_key == "footprint-drift:host:nur-h3"]
    assert "nur-h3" in s.title


def test_footprint_drift_spread_arm(store, monkeypatch):
    summary = [
        {
            "job_type": "fat",
            "size_name": None,
            "size_value": None,
            "n": 30,
            "rss_p50_mb": 100.0,
            "rss_p95_mb": 900.0,
            "cpu_p50_s": 1.0,
            "cpu_p95_s": 2.0,
        },
        {
            "job_type": "thin",
            "size_name": None,
            "size_value": None,
            "n": 30,
            "rss_p50_mb": 100.0,
            "rss_p95_mb": 150.0,
            "cpu_p50_s": 1.0,
            "cpu_p95_s": 2.0,
        },
        {
            "job_type": "rare",
            "size_name": None,
            "size_value": None,
            "n": 5,
            "rss_p50_mb": 10.0,
            "rss_p95_mb": 900.0,
            "cpu_p50_s": 1.0,
            "cpu_p95_s": 2.0,
        },
    ]
    monkeypatch.setattr(store, "job_footprint_summary", lambda days=None: summary)
    out = nursery._detect_footprint_drift(store)
    keys = {s.fingerprint_key for s in out}
    assert "footprint-drift:spread:fat" in keys
    assert "footprint-drift:spread:thin" not in keys  # ratio 1.5
    assert "footprint-drift:spread:rare" not in keys  # n < 20


def test_leaderless_group_has_no_owner() -> None:
    rows = [
        {
            "pid": 11,
            "pgid": 10,
            "ppid": 1,
            "rss_mb": 400.0,
            "cpu": 0.0,
            "age_s": 1.0,
            "owner": "reto",
            "comm": "vm",
        },
        {
            "pid": 12,
            "pgid": 10,
            "ppid": 1,
            "rss_mb": 400.0,
            "cpu": 0.0,
            "age_s": 1.0,
            "owner": "deploy",
            "comm": "vm",
        },
    ]
    (g,) = hb._process_groups(rows)
    assert g["owner"] is None


def test_worker_service_census_includes_budget_and_measured_load(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_census_io(monkeypatch, rows=[_row(410, 410, 1, rss_mb=80.0, cpu=5.0)])
    _mint_hold(store, "maple", 4096, "maple:worker-service:embedder:410")

    result = hb._admission_census(store, "maple")

    assert result["unadmitted"] == []
    assert result["worker_services"] == [
        {
            "name": "embedder",
            "pgid": 410,
            "mem_mb": 4096,
            "measured_cpu_milli": 50,
            "measured_mem_mb": 80.0,
        }
    ]
