"""The factory stop: one function, its scope, and who stands down (gr8888530)."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from precis.workers import core_gripe_run as kit
from precis.workers import factory_stop, sweeper
from precis.workers.job_types import plan_dispatch

SINCE = datetime(2026, 12, 4, 12, 59, 44, tzinfo=UTC)
ACTOR = "claude-coordinator: Reto asked to stop the factory for the cutover"
_ANY: Any = object()


class _Conn:
    def __init__(self, row: tuple[Any, ...] | None) -> None:
        self.row = row
        self.queries: list[tuple[str, Any]] = []

    def execute(self, query: str, params: Any = None) -> Any:
        self.queries.append((query, params))
        return SimpleNamespace(fetchone=lambda: self.row)


class _Store:
    def __init__(self, row: tuple[Any, ...] | None) -> None:
        self.conn = _Conn(row)

        @contextmanager
        def connection() -> Any:
            yield self.conn

        self.pool = SimpleNamespace(connection=connection)


def _on() -> factory_stop.FactoryStop:
    return factory_stop.FactoryStop(
        on=True,
        source="service_config plan_dispatch prio 0 on host *",
        since=SINCE,
        by="claude-coordinator",
        why="the cutover",
    )


@pytest.fixture(autouse=True)
def _no_env_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(factory_stop.ENV, raising=False)


# ── the function ───────────────────────────────────────────────────────


def test_off_without_a_row() -> None:
    store = _Store(None)
    stop = factory_stop.state(store)
    assert not stop.on
    assert stop.reason() is None
    assert stop.describe() == "factory stop off"
    query, params = store.conn.queries[0]
    assert "service_config" in query and "prio = 0" in query
    assert params == ("plan_dispatch",)


def test_on_from_the_row_with_since_by_and_why() -> None:
    stop = factory_stop.state(_Store(("*", SINCE, ACTOR)))
    assert stop.on
    assert stop.since == SINCE
    assert stop.by == "claude-coordinator"
    assert stop.why == "Reto asked to stop the factory for the cutover"
    assert stop.source == "service_config plan_dispatch prio 0 on host *"
    assert "automatic" in stop.scope and "--during-stop" in stop.scope
    assert stop.describe() == (
        "factory stop since 2026-12-04 12:59Z by claude-coordinator: "
        "Reto asked to stop the factory for the cutover "
        "(service_config plan_dispatch prio 0 on host *)"
    )
    reason = stop.reason()
    assert reason is not None
    assert reason.startswith("service_config plan_dispatch prio 0 on host *")
    assert "since 2026-12-04 12:59Z" in reason


def test_an_actor_without_a_why_and_no_actor() -> None:
    assert factory_stop.state(_Store(("n1", SINCE, "console"))).by == "console"
    bare = factory_stop.state(_Store(("n1", SINCE, None)))
    assert bare.on and bare.by is None and bare.why is None
    assert bare.describe().startswith("factory stop since 2026-12-04 12:59Z (")


def test_the_env_switch_wins_and_keeps_its_bare_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(factory_stop.ENV, "OFF")
    store = _Store(None)
    stop = factory_stop.state(store)
    assert stop.on and stop.since is None
    assert stop.reason() == "PRECIS_FACTORY=off"
    assert stop.since_text() == "an unknown time"
    assert store.conn.queries == []


def test_read_only_reason_is_the_function_plus_params_dry_run() -> None:
    assert plan_dispatch.read_only_reason(_Store(None)) is None
    assert plan_dispatch.read_only_reason(_Store(None), {"dry_run": True}) == (
        "params.dry_run"
    )
    reason = plan_dispatch.read_only_reason(_Store(("*", SINCE, ACTOR)))
    assert reason is not None and "prio 0" in reason and "since" in reason


# ── the sweeper's unpark stands down ───────────────────────────────────


def test_unpark_stands_down_while_the_stop_is_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(factory_stop, "state", lambda store: _on())
    monkeypatch.setattr(sweeper, "_autocatpath_engine_version", lambda: "v2")
    monkeypatch.setattr(
        sweeper,
        "_enumerate_engine_mismatch_latched",
        lambda store, **k: [sweeper._ParkedLeaf(9)],
    )
    monkeypatch.setattr(
        sweeper,
        "_enumerate_parked_leaves",
        lambda store, **k: [sweeper._ParkedLeaf(1), sweeper._ParkedLeaf(2)],
    )

    def written(*a: Any, **k: Any) -> str:
        pytest.fail("the unpark pass wrote during the stop")

    monkeypatch.setattr(sweeper, "_transition_unpark", written)
    monkeypatch.setattr(sweeper, "_transition_engine_rearm", written)
    with caplog.at_level(logging.WARNING, logger=sweeper.log.name):
        assert sweeper._run_unpark_pass(_ANY, limit=5) == 0
    assert "3 would unpark; stood down: factory stop since 2026-12-04 12:59Z" in (
        caplog.text
    )


def test_stand_down_line_and_off_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    store: Any = object()
    monkeypatch.setattr(factory_stop, "state", lambda store: _on())
    assert sweeper.unpark_stand_down(store, would=lambda: 2) == (
        "2 would unpark; stood down: factory stop since 2026-12-04 12:59Z"
    )

    def broken() -> int:
        raise RuntimeError("count failed")

    assert sweeper.unpark_stand_down(store, would=broken) == (
        "0 would unpark; stood down: factory stop since 2026-12-04 12:59Z"
    )
    monkeypatch.setattr(
        factory_stop, "state", lambda store: factory_stop.FactoryStop(on=False)
    )
    assert (
        sweeper.unpark_stand_down(store, would=lambda: pytest.fail("counted")) is None
    )


def test_unpark_runs_when_the_stop_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        factory_stop, "state", lambda store: factory_stop.FactoryStop(on=False)
    )
    monkeypatch.setattr(sweeper, "_autocatpath_engine_version", lambda: "")
    monkeypatch.setattr(
        sweeper,
        "_enumerate_parked_leaves",
        lambda store, **k: [sweeper._ParkedLeaf(1), sweeper._ParkedLeaf(2)],
    )
    monkeypatch.setattr(sweeper, "_transition_unpark", lambda store, i: "unparked")
    assert sweeper._run_unpark_pass(_ANY, limit=5) == 2


# ── the per-root tick is explicit during the stop ──────────────────────


def _pass(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    def run_pass(store: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return plan_dispatch.PassResult(dry_run=False)

    monkeypatch.setattr(plan_dispatch, "run_pass", run_pass)
    return calls


def test_the_root_tick_refuses_during_the_stop_without_the_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _pass(monkeypatch)
    monkeypatch.setattr(factory_stop, "state", lambda store: _on())
    with pytest.raises(kit.FactoryStopped) as refused:
        kit.tick(object(), 4)
    text = str(refused.value)
    assert text.startswith("refusing: factory stop since 2026-12-04 12:59Z")
    assert "--during-stop" in text and "td4" in text
    assert "\n" not in text
    assert calls == []


def _cli(monkeypatch: pytest.MonkeyPatch) -> tuple[list[Any], list[bool]]:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    closed: list[bool] = []
    store = SimpleNamespace(pool=SimpleNamespace(close=lambda: closed.append(True)))
    monkeypatch.setattr(kit, "_store", lambda *a, **k: store)
    return _pass(monkeypatch), closed


_TICK = ["tick", "--database-url", "postgresql://unused", "--root", "4"]


@pytest.mark.parametrize("cadence", [["--once"], ["--every", "0.01"]])
def test_a_refused_tick_exits_non_zero_with_one_plain_line(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cadence: list[str],
) -> None:
    calls, closed = _cli(monkeypatch)
    monkeypatch.setattr(factory_stop, "state", lambda store: _on())
    assert kit.main([*_TICK, *cadence]) == kit.STOPPED_EXIT != 0
    out = capsys.readouterr()
    lines = out.out.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("refusing: factory stop since 2026-12-04 12:59Z")
    assert lines[0].endswith("pass --during-stop.")
    assert out.err == ""
    assert calls == [] and closed == [True]


def test_a_stop_set_mid_loop_halts_an_unflagged_every_loop(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls, closed = _cli(monkeypatch)
    states = iter([factory_stop.FactoryStop(on=False), _on()])
    monkeypatch.setattr(factory_stop, "state", lambda store: next(states))
    slept: list[float] = []
    monkeypatch.setattr(kit.time, "sleep", slept.append)
    assert kit.main([*_TICK, "--every", "5"]) == kit.STOPPED_EXIT
    assert calls == [{"roots": [4]}] and slept == [5.0] and closed == [True]
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("plan_dispatch:")
    assert lines[-1].startswith("refusing: factory stop since")


def test_once_and_every_run_as_before_when_the_stop_is_off(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls, _closed = _cli(monkeypatch)
    monkeypatch.setattr(
        factory_stop, "state", lambda store: factory_stop.FactoryStop(on=False)
    )
    assert kit.main([*_TICK, "--once"]) == 0
    assert calls == [{"roots": [4]}]

    class Done(Exception):
        pass

    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 2:
            raise Done

    monkeypatch.setattr(kit.time, "sleep", sleep)
    with pytest.raises(Done):
        kit.main([*_TICK, "--every", "7"])
    assert len(calls) == 3 and slept == [7.0, 7.0]
    out = capsys.readouterr().out
    assert out.count("plan_dispatch:") == 3 and "factory stop" not in out


def test_a_flagged_tick_runs_during_the_stop_from_the_cli(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls, _closed = _cli(monkeypatch)
    monkeypatch.setattr(factory_stop, "state", lambda store: _on())
    assert kit.main([*_TICK, "--once", "--during-stop"]) == 0
    assert calls == [{"roots": [4]}]
    first = capsys.readouterr().out.splitlines()[0]
    assert first.endswith("ticking td4 anyway (--during-stop)")


def test_the_root_tick_runs_during_the_stop_with_the_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _pass(monkeypatch)
    monkeypatch.setattr(factory_stop, "state", lambda store: _on())
    out = kit.tick(object(), 4, during_stop=True)
    assert calls == [{"roots": [4]}]
    first, _, rest = out.partition("\n")
    assert first.startswith("factory stop since 2026-12-04 12:59Z")
    assert first.endswith("ticking td4 anyway (--during-stop)")
    assert rest.startswith("plan_dispatch:")
    # The announcement is not a stop line for the run kit's scan.
    assert kit.scan([first]) == []


def test_the_root_tick_is_unchanged_when_the_stop_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _pass(monkeypatch)
    monkeypatch.setattr(
        factory_stop, "state", lambda store: factory_stop.FactoryStop(on=False)
    )
    out = kit.tick(object(), 4)
    assert calls == [{"roots": [4]}]
    assert out.startswith("plan_dispatch:")


def test_the_cli_passes_the_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    seen: list[Any] = []
    closed: list[bool] = []
    store = SimpleNamespace(pool=SimpleNamespace(close=lambda: closed.append(True)))
    monkeypatch.setattr(kit, "_store", lambda *a, **k: store)
    monkeypatch.setattr(
        kit, "tick", lambda s, root, *, during_stop: seen.append((root, during_stop))
    )
    base = ["tick", "--database-url", "postgresql://unused", "--root", "4", "--once"]
    assert kit.main(base) == 0
    assert kit.main([*base, "--during-stop"]) == 0
    assert seen == [(4, False), (4, True)]
    assert closed == [True, True]


# ── what the stop deliberately does not touch ──────────────────────────


def test_the_claim_gate_does_not_read_the_stop() -> None:
    """Runs an explicit tick minted during the stop must still be claimed:
    the executor claim gate never consults the factory stop."""
    root = Path(__file__).resolve().parents[1] / "src" / "precis" / "workers"
    for path in (root / "claim_pause.py", root / "executors" / "_common.py"):
        text = path.read_text(encoding="utf-8")
        assert "factory_stop" not in text, path
        assert "read_only_reason" not in text, path


def test_the_whole_graph_tick_still_runs_dry_on_the_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plan_dispatch job: the stop makes its pass a dry run, as before."""
    monkeypatch.setattr(factory_stop, "state", lambda store: _on())
    calls = _pass(monkeypatch)
    chunks: list[Any] = []
    ctx = SimpleNamespace(
        meta={"params": {}},
        store=object(),
        set_meta=lambda **k: None,
        append_chunk=lambda kind, text: chunks.append((kind, text)),
    )
    plan_dispatch._dispatch(ctx, plan_dispatch.SPEC)
    assert len(calls) == 1
    assert calls[0]["dry_run"] is True
    assert calls[0]["roots"] is None
    assert "prio 0" in calls[0]["reason"]
