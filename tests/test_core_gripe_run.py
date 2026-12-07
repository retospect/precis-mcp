"""scripts/core-gripe-run: target guard, core guard, counts, compare, scan."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from precis.workers import core_gripe_run as kit


class _Settings:
    def __init__(self, value: str | None) -> None:
        self.value = value

    def execute(self, query: str) -> Any:
        assert "precis.write_check" in query
        return SimpleNamespace(fetchone=lambda: (self.value,))


def test_target_guard_needs_write_check_unless_production() -> None:
    on: Any = _Settings("on")
    kit.require_target(on, production=False)
    for value in (None, "off", ""):
        off: Any = _Settings(value)
        with pytest.raises(SystemExit, match="precis.write_check is not on"):
            kit.require_target(off, production=False)
        kit.require_target(off, production=True)


def test_core_guard_needs_todo_and_gripe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo")
    with pytest.raises(SystemExit, match="gripe"):
        kit.require_core()
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    kit.require_core()


def test_mint_refuses_before_writing_without_the_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")

    class Conn(_Settings):
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def rollback(self) -> None:
            return None

    monkeypatch.setattr(kit, "_connect", lambda url: Conn("off"))
    from precis.plans import templates

    monkeypatch.setattr(
        templates,
        "mint_gripe_fix_direct",
        lambda *a, **k: pytest.fail("minted on an unguarded database"),
    )
    with pytest.raises(SystemExit):
        kit.mint("postgresql://unused", 1, production=False)


def test_counts_compare_and_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    before = {"refs": 10, "chunks": 20, "ref_tags": 30, "links": 40}
    after = {**before, "links": 41}
    assert kit.compare(before, before) == []
    assert kit.compare(before, after) == ["links: 40 -> 41"]
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(
        '{"refs": 10, "chunks": 20, "ref_tags": 30, "links": 40}', encoding="utf-8"
    )
    b.write_text(
        '{"refs": 10, "chunks": 20, "ref_tags": 30, "links": 41}', encoding="utf-8"
    )
    assert kit.main(["compare", str(a), str(a)]) == 0
    assert kit.main(["compare", str(a), str(b)]) == 1


def test_scan_names_each_stop_line() -> None:
    log = [
        "INFO plan_dispatch: dispatched run_slice td5",
        "INFO ship: FIX ratchet landed",
        "WARNING land_slice td5: land failed: conflict",
        "report: 1 unexpected",
        "report: 0 unexpected",
        "ERROR _step_dispatch: source-hold readers are not on core yet",
        "INFO gripe gr9: resolved comment written",
    ]
    hits = kit.scan(log)
    assert [h.split(":", 1)[0] for h in hits] == [
        "STOP fix commit",
        "STOP land failure",
        "STOP unexpected difference",
        "STOP core refusal",
    ]


def test_queue_lists_only_ssh_node_runs_outside_the_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import nullcontext

    from precis import jobapi

    seen: list[Any] = []

    def runs(connection: Any, where: Any, **kwargs: Any) -> list[Any]:
        seen.append(where)
        return [
            SimpleNamespace(id=1, job_type="run_slice", state="queued", record=5),
            SimpleNamespace(id=2, job_type="land_slice", state="running", record=77),
            SimpleNamespace(id=3, job_type="compute", state="queued", record=None),
        ]

    monkeypatch.setattr(jobapi, "runs", runs)
    monkeypatch.setattr(kit, "tree", lambda store, root: {4, 5, 6})
    store = SimpleNamespace(pool=SimpleNamespace(connection=lambda: nullcontext()))
    assert kit.strays(store, 4) == [
        "run 2 land_slice running record 77",
        "run 3 compute queued record None",
    ]
    assert seen[0].executor == "ssh_node"


def test_tick_and_queue_refuse_off_job_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.delenv("PRECIS_JOB_RUN", raising=False)
    monkeypatch.setattr(kit, "_store", lambda *a, **k: pytest.fail("connected"))
    for command in ("tick", "queue"):
        with pytest.raises(SystemExit, match="PRECIS_JOB_RUN"):
            kit.main([command, "--database-url", "postgresql://unused", "--root", "4"])


def test_tick_runs_one_scoped_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    from precis.workers.job_types import plan_dispatch

    calls: list[Any] = []

    def run_pass(store: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return SimpleNamespace(summary=lambda: "1 dispatched")

    monkeypatch.setattr(plan_dispatch, "run_pass", run_pass)
    assert kit.tick(object(), 4) == "1 dispatched"
    assert calls == [{"roots": [4]}]


def test_mint_refuses_a_gripe_with_an_unlanded_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.plans import templates
    from precis.workers import gripe_dispatch

    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    closed: list[bool] = []
    store = SimpleNamespace(pool=SimpleNamespace(close=lambda: closed.append(True)))
    monkeypatch.setattr(kit, "_store", lambda url, production: store)
    monkeypatch.setattr(
        gripe_dispatch, "open_build_roots", lambda s, ids: {ids[0]: [41, 42]}
    )
    monkeypatch.setattr(
        templates,
        "mint_gripe_fix_direct",
        lambda *a, **k: pytest.fail("minted a second chain"),
    )
    with pytest.raises(
        SystemExit, match=r"gr7 already has an unlanded chain \(td41, td42\)"
    ):
        kit.mint("postgresql://unused", 7, production=False)
    assert closed == [True]


def test_cancel_goes_through_the_job_door(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import nullcontext

    from precis.todocore import plan as todocore_plan
    from precis.todocore import read as todocore_read
    from precis.workers import state_runs

    monkeypatch.setattr(todocore_read, "reader", lambda connection: object())
    monkeypatch.setattr(
        todocore_plan,
        "subtree",
        lambda content, root: [(SimpleNamespace(id=4), 0), (SimpleNamespace(id=5), 1)],
    )
    asked: list[Any] = []
    cancelled: list[int] = []
    run = SimpleNamespace(id=9, job_type="run_slice", state="queued", record=5)

    def live(store: Any, ids: Any) -> list[Any]:
        asked.append(sorted(ids))
        return [run]

    def door(connection: Any, id: int) -> str:
        cancelled.append(id)
        return "cancelled"

    monkeypatch.setattr(kit, "live_runs", live)
    monkeypatch.setattr(state_runs, "cancel", door)
    store = SimpleNamespace(pool=SimpleNamespace(connection=lambda: nullcontext()))
    assert kit.cancel(store, 4, dry_run=True) == ["run 9 run_slice queued record 5"]
    assert cancelled == []
    assert kit.cancel(store, 4, dry_run=False) == [
        "run 9 run_slice queued -> cancelled"
    ]
    assert cancelled == [9]
    assert asked[0] == [4, 4, 5]
