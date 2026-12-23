"""An explicitly configured host runs only its chosen worker services."""

from __future__ import annotations

import argparse
import json
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from precis.cli import worker
from precis.workers import job_types, services
from precis.workers.executors import included_job_types


@pytest.fixture(autouse=True)
def clear_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """These switches belong to the test process."""
    for name in (
        "PRECIS_WORKER_SERVICES",
        "PRECIS_INCLUDE_JOB_TYPES",
        "PRECIS_SUSPENDED_JOB_TYPES",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setenv("PRECIS_NODE", "maple")
    monkeypatch.setenv("PRECIS_HOST_NAME", "maple")
    # Keep two providers on a single pass so filtering cannot hide behind
    # a pass-level check. No real local tools run from this fixture.
    for name in ("local_a", "local_b"):
        spec = job_types.JobTypeSpec(
            name=name,
            params_schema={"type": "object"},
            compatible_executors=frozenset({"job_inproc"}),
            requires=frozenset(),
            description="Local test job",
            dispatch=lambda *args: None,
        )
        monkeypatch.setitem(job_types._REGISTRY, name, spec)


def _args(*extra: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    worker.add_parser(parser.add_subparsers())
    return parser.parse_args(["worker", "--profile", "all", *extra])


def test_no_selection_is_the_existing_profile() -> None:
    """A shell or operator using the previous CLI still has the profile defaults."""
    assert services.selected() is None
    assert included_job_types() is None


@pytest.mark.parametrize("configured", ["", "heartbeat", "  "])
def test_idle_host_has_no_claims_or_sidecars(
    configured: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty service list cannot be mistaken for an unrestricted host."""
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", configured)
    selected = services.selected()
    assert selected is not None
    assert selected.passes == {"heartbeat"} and not selected.embedder
    assert selected.jobs == frozenset()
    assert included_job_types() == ()


@pytest.mark.parametrize(
    "bad",
    [
        "missing_service",
        ",",
        "local_a,",
        "derived_drain",
        "embed_batch",
        "heartbeat,,sweeper",
        "w*",
        "factory_land",
        "job_inproc",
        "job_ssh_node",
        "job_coordinator",
        "coordinator",
        "ssh_node",
    ],
)
def test_misspellings_and_broad_executor_names_never_start(
    bad: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject invalid configuration before requesting a connection."""
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", bad)
    monkeypatch.setattr(
        worker, "resolve_dsn", lambda *_: pytest.fail("opened database")
    )
    with pytest.raises(SystemExit) as exc:
        worker.run(_args("--once"))
    assert exc.value.code == 2


@pytest.mark.parametrize("flags", [("--only", "job_inproc"), ("--skip", "heartbeat")])
def test_one_source_of_selection(
    flags: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator's ad-hoc overrides cannot silently replace a machine assignment."""
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "local_a")
    with pytest.raises(SystemExit) as exc:
        worker.run(_args(*flags))
    assert exc.value.code == 2


def test_two_jobs_share_one_selected_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    """Registration is derived from the installed job type and deduplicated."""
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "local_a, local_b,wake_runner")
    selected = services.selected()
    assert selected and selected.passes == {"heartbeat", "job_inproc", "wake_runner"}
    assert selected.jobs == {"local_a", "local_b"}
    assert included_job_types() == ("local_a", "local_b")
    monkeypatch.setenv("PRECIS_INCLUDE_JOB_TYPES", "local_b,other")
    assert included_job_types() == ("local_b",)
    monkeypatch.setenv("PRECIS_INCLUDE_JOB_TYPES", "other")
    assert included_job_types() == ()


def test_unknown_executor_is_not_a_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """A job installed for another executor cannot widen the set of starts."""
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "outside")
    monkeypatch.setattr(
        job_types,
        "get_job_type",
        lambda _: SimpleNamespace(name="outside", compatible_executors={"other"}),
    )
    with pytest.raises(ValueError, match="outside"):
        services.selected()


def test_show_services_checks_installed_binding_without_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """The deployment can inspect this host's plan before starting the process."""
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "local_a,embedder")
    monkeypatch.setattr("precis.workers.local_services._CONFIG_DIR", tmp_path)
    (tmp_path / "worker-embedder.json").write_text(
        json.dumps(
            {
                "argv": ["/usr/bin/true"],
                "env": {},
                "url": "http://localhost:8181",
                "cpu_milli": 500,
                "mem_mb": 256,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("PRECIS_SUSPENDED_JOB_TYPES", "local_a")
    monkeypatch.setattr(
        worker, "resolve_dsn", lambda *_: pytest.fail("opened database")
    )
    worker.run(_args("--show-services"))
    details = json.loads(capsys.readouterr().out)
    assert details["passes"] == ["heartbeat", "job_inproc"]
    assert details["jobs"] == ["local_a"]
    assert details["suspended"] == ["local_a"]
    assert details["local"] == ["embedder"]


def test_machine_limit_and_live_priority_intersect_in_claim_transaction(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wildcard can dim a job and a local row can re-enable only selected work."""
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "local_a,local_b")
    with store.pool.connection() as conn, conn.transaction(force_rollback=True):
        requested = {"local_a", "local_b", "elsewhere"}

        def allowed(lane: str = "job_inproc") -> set[str]:
            return services.enabled_jobs(conn, "maple", lane, requested)

        def priority(host: str, name: str, prio: int) -> None:
            conn.execute(
                "INSERT INTO service_config(host,service,prio) VALUES(%s,%s,%s) "
                "ON CONFLICT(host,service) DO UPDATE SET prio=EXCLUDED.prio",
                (host, name, prio),
            )

        assert allowed() == {"local_a", "local_b"}
        assert not allowed("ssh_node")
        priority("maple", "elsewhere", 10)
        priority("alder", "local_a", 0)
        priority("*", "local_b", 0)
        assert allowed() == {"local_a"}
        priority("maple", "local_b", 4)
        assert allowed() == {"local_a", "local_b"}
        priority("maple", "job_inproc", 0)
        assert not allowed()
        priority("maple", "job_inproc", 2)
        priority("maple", "local_a", 0)
        assert allowed() == {"local_b"}
        assert requested == {"local_a", "local_b", "elsewhere"}


@pytest.mark.parametrize("flag", ["--once", "--show-services"])
@pytest.mark.parametrize("service", ["local_b", "wake_runner", "sweeper"])
def test_selected_job_cannot_boot_on_the_old_queue(
    service: str,
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
) -> None:
    """Named work requires the run table before acquiring any resources."""
    monkeypatch.delenv("PRECIS_JOB_RUN")
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", service)
    monkeypatch.setattr(
        worker, "resolve_dsn", lambda *_: pytest.fail("opened database")
    )
    with pytest.raises(SystemExit) as exc:
        worker.run(_args(flag))
    assert exc.value.code == 2


@pytest.mark.parametrize("config", [None, "{}", "bad json"])
def test_selected_embedder_requires_configuration(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: str | None,
) -> None:
    """An explicit embedder never quietly disappears from a machine's plan."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "embedder")
    monkeypatch.setattr("precis.workers.local_services._CONFIG_DIR", tmp_path)
    if config is not None:
        (tmp_path / "worker-embedder.json").write_text(config, encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        worker.run(_args("--show-services"))
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "configured,expected",
    [
        ("", {"heartbeat"}),
        ("wake_runner", {"heartbeat", "wake_runner"}),
        ("derive", {"heartbeat", "derive"}),
        ("local_a,local_b", {"heartbeat", "job_inproc"}),
    ],
)
def test_machine_boot_registers_exactly_its_services(
    store: Any, monkeypatch: pytest.MonkeyPatch, configured: str, expected: set[str]
) -> None:
    """A positive table row cannot enable a pass not assigned to this host."""
    from precis.store import Store
    from precis.workers.runner import _service_name
    from precis.workers.service_config import ServiceConfigResolver, set_service_prio

    monkeypatch.setenv("PRECIS_WORKER_SERVICES", configured)
    monkeypatch.setattr(worker, "resolve_dsn", lambda _: "postgresql://unused/db")
    if configured == "derive":
        from contextlib import nullcontext

        monkeypatch.setattr("precis.content.is_copied", lambda store: True)
        monkeypatch.setattr("mcp_dispatch_pg.Pool", lambda *a, **kw: nullcontext())
        monkeypatch.setattr("precis.derive.loop.configured_embedder", lambda: object())
    monkeypatch.setattr(
        "precis.store.migrate.check_schema_at_startup", lambda *a, **kw: None
    )
    monkeypatch.setattr(Store, "connect", lambda _: store)
    monkeypatch.setattr(Store, "close", lambda _: None)
    for binding in (
        "secrets.adopt_process_store",
        "route_log.bind_store",
        "budget.bind_store",
        "settings.bind_store",
        "workers.heartbeat.advertise_boot_id_now",
    ):
        monkeypatch.setattr("precis." + binding, lambda *_: None)
    monkeypatch.setattr(worker, "_attach_db_log_handler", lambda _: None)
    monkeypatch.setattr(worker, "_install_signal_handlers", lambda stop: None)
    monkeypatch.setattr(
        "precis.utils.llm.local_serving.release_process_holds", lambda: None
    )
    resolver = ServiceConfigResolver(store, "maple", ttl_s=0.0)
    monkeypatch.setattr(worker, "ServiceConfigResolver", lambda *_: resolver)
    rotations = []

    def inspect(
        handlers: Any, *args: Any, ref_passes: Any, pass_gate: Any, **kwargs: Any
    ) -> None:
        rotations.append({_service_name(p) for p in ref_passes})
        assert handlers == []
        set_service_prio(store, "maple", "job_ssh_node", 5)
        assert not pass_gate("job_ssh_node")
        for name in expected:
            assert pass_gate(name)
            set_service_prio(store, "maple", name, 0)
            assert not pass_gate(name)

    monkeypatch.setattr(worker, "run_loop", inspect)
    worker.run(_args("--once"))
    assert rotations == [expected]
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT payload FROM worker_logs "
            "WHERE logger = 'precis.cli.worker' AND message = 'worker: started'"
        ).fetchone()
    assert row is not None
    boot = row[0]
    assert boot["profile"] == "assigned"
    assert boot["services"]["passes"] == sorted(expected)
    assignment = services.selected()
    assert assignment is not None and boot["services"] == assignment.describe()


@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ("", set()),
        ("sweeper,wake_runner", set()),
        ("local_a", set()),
        ("local_b", set()),
        ("derive", set()),
        ("embedder", {"embedder"}),
    ],
)
def test_advertise_only_assigned_tools(
    setting: str,
    expected: set[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reassignment withdraws the offer without probing unselected programs."""
    from precis.workers import capability_probe as cp

    monkeypatch.setenv("PRECIS_WORKER_SERVICES", setting)
    seen: set[str] = set()

    def check(token: str) -> int:
        seen.add(token)
        return 2

    for token in cp._PROBES:
        monkeypatch.setitem(cp._PROBES, token, partial(check, token))
    reply = cp.probe_host_resources()
    assert {"git", "uv_bin", "codex_bin", "claude_bin", "embedder"} <= reply.keys()
    assert seen == expected
    assert {token for token, count in reply.items() if count} == expected
    assert all(value == 0 for key, value in reply.items() if key not in expected)


@pytest.mark.parametrize(
    ("lane", "worker_pass"),
    [("ssh_node", "job_ssh_node"), ("coordinator", "job_coordinator")],
)
def test_provider_resources_and_pass_match_assignment(
    lane: str, worker_pass: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Include installed placement and conditional requirements in heartbeat probes."""
    from precis.workers import capability_probe as cp
    from precis.workers import registry

    name = "test_" + lane
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", name)
    spec = SimpleNamespace(
        name=name,
        compatible_executors={lane},
        requires=frozenset(),
        conditional_requires=lambda params: frozenset({"uv_bin"}),
    )
    row = SimpleNamespace(
        name=name,
        kind=registry.ServiceKind.JOB,
        requires={"gpu"},
        placement={"git"},
    )
    monkeypatch.setattr(job_types, "get_job_type", lambda _: spec)
    monkeypatch.setattr(job_types, "known_job_types", lambda: [name])
    monkeypatch.setattr(registry, "all_services", lambda: (row,))
    for token in cp._PROBES:
        monkeypatch.setitem(cp._PROBES, token, lambda: 1)
    selection = services.selected()
    assert selection and selection.passes == {"heartbeat", worker_pass}
    assert {"gpu", "git", "uv_bin"} <= cp.capability_vocabulary()
    reply = cp.probe_host_resources()
    assert reply["gpu"] == reply["git"] == reply["uv_bin"] == 1
    assert reply["embedder"] == 0
    monkeypatch.setenv("PRECIS_SUSPENDED_JOB_TYPES", name)
    assert set(cp.probe_host_resources().values()) == {0}
    monkeypatch.delenv("PRECIS_SUSPENDED_JOB_TYPES")
    monkeypatch.setenv("PRECIS_INCLUDE_JOB_TYPES", "elsewhere")
    assert set(cp.probe_host_resources().values()) == {0}


@pytest.mark.parametrize("node", [None, "", "cedar"])
def test_worker_claims_use_one_host_identity(
    node: str | None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "local_a")
    if node is None:
        monkeypatch.delenv("PRECIS_NODE")
    else:
        monkeypatch.setenv("PRECIS_NODE", node)
    with pytest.raises(SystemExit) as exc:
        worker.run(_args("--show-services"))
    assert exc.value.code == 2
    assert "PRECIS_NODE" in capsys.readouterr().err


def test_conditional_tools_belong_to_the_assigned_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job whose needs depend on its parameters offers every host program."""
    from precis.workers import capability_probe as cp

    job, expected = "local_cond", set(cp._PROGRAM_TOOLS)
    spec = job_types.JobTypeSpec(
        name=job,
        params_schema={"type": "object"},
        compatible_executors=frozenset({"job_inproc"}),
        requires=frozenset(),
        description="Conditional scope",
        dispatch=lambda *args: None,
        conditional_requires=lambda params: frozenset(expected),
    )
    monkeypatch.setitem(job_types._REGISTRY, job, spec)
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", job)
    seen: set[str] = set()

    def check(token: str) -> int:
        seen.add(token)
        return 1

    for token in cp._PROBES:
        monkeypatch.setitem(cp._PROBES, token, partial(check, token))
    offers = cp.probe_host_resources()
    assert seen == expected
    assert {token for token, count in offers.items() if count} == expected
    seen.clear()
    monkeypatch.setenv("PRECIS_SUSPENDED_JOB_TYPES", job)
    assert not any(cp.probe_host_resources().values())
    assert not seen


@pytest.mark.parametrize(
    "flags",
    [
        ("--once",),
        ("--only", "job_inproc"),
        ("--only", "sweeper"),
        ("--only", "wake_runner"),
    ],
)
def test_operator_profile_never_opens_the_old_queue(
    monkeypatch: pytest.MonkeyPatch, flags: tuple[str, ...]
) -> None:
    monkeypatch.delenv("PRECIS_JOB_RUN")
    monkeypatch.setattr(
        worker, "resolve_dsn", lambda *_: pytest.fail("opened database")
    )
    with pytest.raises(SystemExit) as exc:
        worker.run(_args(*flags))
    assert exc.value.code == 2


@pytest.mark.parametrize("lane", ["job_inproc", "ssh_node", "coordinator"])
def test_named_job_needs_a_compatible_executor_for_its_fixed_program(
    monkeypatch: pytest.MonkeyPatch, lane: str
) -> None:
    """A provider can declare its tool without adding a separate service row."""
    from precis.workers import capability_probe as cp

    spec = job_types.JobTypeSpec(
        name=f"needs_claude_{lane}",
        params_schema={"type": "object"},
        compatible_executors=frozenset({lane}),
        requires=frozenset({"claude_bin"}),
        description="Local test job",
        dispatch=lambda *args: None,
    )
    monkeypatch.setitem(job_types._REGISTRY, spec.name, spec)
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", spec.name)
    if lane != "coordinator":
        # A static executor requirement is different from a tool chosen
        # by a specific run's parameters.
        with pytest.raises(ValueError, match=f"{lane}.*claude_bin"):
            services.selected()
        return
    for token in cp._PROBES:
        monkeypatch.setitem(cp._PROBES, token, lambda: 1)
    offers = cp.probe_host_resources()
    assert offers["claude_bin"] == 1
    assert offers["codex_bin"] == offers["uv_bin"] == offers["git"] == 0
    monkeypatch.setenv("PRECIS_SUSPENDED_JOB_TYPES", spec.name)
    assert cp.probe_host_resources()["claude_bin"] == 0


def test_status_distinguishes_unassigned_and_idle_without_connecting(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from precis import __version__
    from precis.cli.main import main

    monkeypatch.setattr("sys.argv", ["precis", "status"])
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,alert,seal")
    monkeypatch.delenv("PRECIS_WORKER_SERVICES", raising=False)
    monkeypatch.setattr(
        worker.Store, "connect", lambda *_a, **_k: pytest.fail("opened database")
    )
    main()
    details = json.loads(capsys.readouterr().out)
    assert details["version"] == __version__
    assert details["host"] == "maple"
    assert details["content"] == ["alert", "memory", "seal", "todo"]
    assert details["worker"] is None
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "")
    main()
    assert json.loads(capsys.readouterr().out)["worker"]["passes"] == ["heartbeat"]


def test_status_matches_preflight_and_refuses_wrong_host(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from precis.cli.main import main

    monkeypatch.setattr("sys.argv", ["precis", "status"])
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "local_a,derive")
    monkeypatch.setenv("PRECIS_SUSPENDED_JOB_TYPES", "local_a")
    main()
    details = json.loads(capsys.readouterr().out)
    assert details["job_run"] is True
    worker.run(_args("--show-services"))
    assert details["worker"] == json.loads(capsys.readouterr().out)
    monkeypatch.setenv("PRECIS_NODE", "oak")
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert "PRECIS_NODE" in capsys.readouterr().err
