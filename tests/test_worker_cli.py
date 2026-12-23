"""CLI and service catalogue of the single installed worker."""

from __future__ import annotations

import json
from contextlib import ExitStack, nullcontext
from threading import Event
from unittest.mock import Mock

import pytest

from precis.cli import worker
from precis.cli._worker_passes import PASSES, build_ref_passes
from precis.cli.main import _build_parser
from precis.workers.registry import SERVICES, ServiceKind, service_names_for_profile
from precis.workers.runner import _service_name

EXPECTED = {
    "heartbeat",
    "sweeper",
    "wake_runner",
    "derive",
    "maintenance",
    "quota_probe",
    "quota_check",
    "job_ssh_node",
    "job_inproc",
    "job_coordinator",
}


def test_operator_cannot_start_a_profile_with_no_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse

    from precis.cli import worker

    parser = argparse.ArgumentParser()
    worker.add_parser(parser.add_subparsers())
    monkeypatch.delenv("PRECIS_WORKER_SERVICES", raising=False)
    monkeypatch.setattr(
        worker, "resolve_dsn", lambda *_: pytest.fail("opened a database")
    )
    with pytest.raises(SystemExit) as exc:
        worker.run(
            parser.parse_args(["worker", "--only", "heartbeat", "--skip", "heartbeat"])
        )
    assert exc.value.code == 2


def test_worker_catalogue_matches_every_installed_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert set(PASSES) == EXPECTED
    assert {s.name for s in SERVICES if s.ref_pass} == EXPECTED
    assert {s.name for s in SERVICES if s.kind == ServiceKind.PASS} == EXPECTED
    assert len({s.name for s in SERVICES}) == len(SERVICES)
    system = service_names_for_profile("system")
    agent = service_names_for_profile("agent")
    assert (
        service_names_for_profile("all")
        == system | agent
        == EXPECTED - {"derive", "maintenance", "quota_probe", "quota_check"}
    )
    monkeypatch.setattr("precis.content.is_copied", lambda store: True)
    monkeypatch.setattr("precis.derive.loop.configured_embedder", lambda: object())
    monkeypatch.setattr("mcp_dispatch_pg.Pool", lambda *a, **kw: nullcontext())
    with ExitStack() as stack:
        passes = build_ref_passes(
            Mock(),
            EXPECTED,
            once=True,
            dsn="postgresql://unused/db",
            stack=stack,
            stop=Event(),
        )
        assert tuple(_service_name(p) for p in passes) == PASSES


@pytest.mark.parametrize("flag", ["--only", "--skip"])
def test_worker_accepts_each_registered_pass_and_rejects_an_unknown_entry(
    flag: str,
) -> None:
    parser = _build_parser(("worker",))
    args = parser.parse_args(
        ["worker", "--once", *(arg for name in PASSES for arg in (flag, name))]
    )
    assert getattr(args, flag[2:]) == list(PASSES)
    assert args.once and args.profile == "system" and not args.migrate
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["worker", flag, "heartbeat", flag, "missing"])
    assert exc.value.code == 2


def test_status_is_the_same_offline_plan(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = _build_parser(("worker",))
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "sweeper")
    monkeypatch.setattr(
        worker, "resolve_dsn", lambda *_: pytest.fail("opened database")
    )
    for name in ("--status", "--show-services"):
        worker.run(parser.parse_args(["worker", name]))
        details = json.loads(capsys.readouterr().out)
        assert details["passes"] == ["heartbeat", "sweeper"] and details["jobs"] == []


@pytest.mark.parametrize("size", ["0", "-1"])
def test_nonpositive_batch_refused_before_open(
    monkeypatch: pytest.MonkeyPatch, size: str
) -> None:
    monkeypatch.delenv("PRECIS_WORKER_SERVICES", raising=False)
    monkeypatch.setattr(
        worker, "resolve_dsn", lambda *_: pytest.fail("opened database")
    )
    args = _build_parser(("worker",)).parse_args(["worker", "--batch-size", size])
    with pytest.raises(SystemExit) as exc:
        worker.run(args)
    assert exc.value.code == 2
