"""The database-free load seam: one snapshot in, one view out (me8893822)."""

from __future__ import annotations

import argparse
import ast
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp_dispatch import BAD_INPUT, DispatchError
from precis_load import actions, cli, source
from precis_load import view as report
from precis_load.actions import LoadActions
from precis_load.overlay import DisplayOverlay, OfferingOverlay
from precis_load.policy import Pool
from precis_load.readings import WindowReading

from precis.load import hosts, plugin, serving, view

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
WEEK = "llm:codex:weekly"


def _offering(
    label: str, rank: int, billing: str, group: str, *pools: str
) -> OfferingOverlay:
    return OfferingOverlay(
        key=f"{label.lower()}@fixture",
        label=label,
        provider=label.lower(),
        model=f"{label.lower()}-1",
        effort=None,
        cleverness_rank=rank,
        billing=billing,
        pools=pools,
        group=group,
    )


OVERLAY = DisplayOverlay(
    1,
    (
        _offering("Codex", 1, "subscription", "plan", WEEK),
        _offering("Kimi", 2, "subscription", "code"),
        _offering("Router", 3, "metered", "code"),
    ),
    "fixture",
)


def _pool(key: str, used: float, reported_at: datetime) -> Pool:
    return Pool(
        provider=key,
        capacity=1,
        refill_per_sec=1.0,
        tokens=1.0,
        daily_cap=None,
        cls="llm-api",
        unit="percent",
        limit_reported=100.0,
        used_reported=used,
        remaining_reported=100.0 - used,
        reported_at=reported_at,
        source="provider",
        confidence=None,
        reset_rule="rolling:604800",
        resets_at=NOW + timedelta(days=2),
        expires_at=None,
        parked_until=None,
        stale=False,
    )


def _snapshot(*readings: WindowReading) -> source.LoadSnapshot:
    return source.LoadSnapshot(
        overlay=OVERLAY,
        pools=source.PoolBook(
            {WEEK: _pool(WEEK, 20.0, NOW - timedelta(minutes=5))}, "from a fixture"
        ),
        hosts=source.HostsBlock(
            (source.HostRow("mac1", 0.5, 0.4, 42.0, 1.0, 12.0, False),)
        ),
        serving=source.ServingBlock((), "no host reports serving metrics"),
        taken_at=NOW,
        readings=readings,
    )


class _Source:
    def __init__(self, snap: source.LoadSnapshot) -> None:
        self.snap, self.calls = snap, 0

    def snapshot(self) -> source.LoadSnapshot:
        self.calls += 1
        return self.snap


class _Fixed:
    vendor = "codex"

    def __init__(self, *readings: WindowReading) -> None:
        self._readings = readings

    def read(self, now: datetime) -> list[WindowReading]:
        return list(self._readings)


def _week(left: float, measured: datetime = NOW) -> WindowReading:
    return WindowReading(
        "codex", "week", left, NOW + timedelta(days=2), "codex rollout", measured
    )


# ── report.collect ──────────────────────────────────────────────────────


def test_collect_builds_the_view_from_exactly_one_snapshot() -> None:
    src = _Source(_snapshot())
    data = report.collect(src)
    assert src.calls == 1
    assert data.generated_at == NOW and data.readings == ()
    assert [r.label for r in data.availability.rows] == ["Codex", "Kimi"]
    assert data.serving is src.snap.serving and data.hosts is src.snap.hosts
    assert data.pools_note == "from a fixture"
    (window,) = data.availability.raw_pools
    assert window.pool_key == WEEK
    assert window.credits_remaining_pct == pytest.approx(80.0)
    assert list(json.loads(report.to_json(data))) == [
        "generated_at",
        "availability",
        "serving",
        "hosts",
        "readings",
        "pools_note",
        "recorded",
    ]


def test_collect_folds_the_snapshots_live_readings_over_the_ledger() -> None:
    fresh, old = _week(40.0), _week(5.0, NOW - timedelta(hours=1))
    data = report.collect(_Source(_snapshot(fresh)))
    assert data.readings == (fresh,)
    assert data.availability.raw_pools[0].credits_remaining_pct == pytest.approx(40.0)
    assert "LIVE PROBES" in report.render(data)
    stale = report.collect(_Source(_snapshot(old)))
    assert stale.availability.raw_pools[0].credits_remaining_pct == pytest.approx(80.0)


@pytest.mark.parametrize(
    "bad",
    [{"billing": ["owned"]}, {"groups": ["nope"]}, {"sort": "fastest"}],
    ids=["billing", "group", "sort"],
)
def test_a_refused_filter_never_reaches_the_source(bad: dict[str, Any]) -> None:
    src = _Source(_snapshot())
    with pytest.raises(ValueError, match="unknown"):
        report.collect(src, **bad)
    assert src.calls == 0


def test_format_view_names_the_three_renderers() -> None:
    data = report.collect(_Source(_snapshot()))
    assert report.format_view(data, "json") == report.to_json(data)
    assert report.format_view(data, "text") == report.render(data)
    assert report.format_view(data) == report.to_toon(data)
    assert report.format_view(data).startswith("# LOAD 2026-12-09 12:00Z")


# ── the host source ─────────────────────────────────────────────────────


def test_pg_source_without_a_database_says_why_and_runs_no_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(view, "default_probes", lambda s: pytest.fail("probes ran"))
    snap = view.PgLoadSource(None, now=NOW).snapshot()
    assert snap.taken_at == NOW and snap.readings == ()
    assert snap.pools.pools == {}
    assert snap.pools.note == "no database: pool ledger unavailable"
    assert (snap.overlay.error or "").startswith("no database")
    assert snap.serving.note == snap.hosts.note == "no database"
    unpinned = view.PgLoadSource(None).snapshot().taken_at
    assert unpinned.utcoffset() == timedelta(0)


def test_pg_source_runs_default_probes_only_when_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Any] = []

    def defaults(store: Any) -> list[Any]:
        asked.append(store)
        return [_Fixed(_week(40.0))]

    monkeypatch.setattr(view, "default_probes", defaults)
    live = view.PgLoadSource(None, now=NOW, live=True).snapshot()
    assert asked == [None] and live.readings == (_week(40.0),)
    explicit = view.PgLoadSource(None, now=NOW, probes=[_Fixed(_week(7.0))]).snapshot()
    assert asked == [None] and explicit.readings == (_week(7.0),)


def test_the_store_first_collect_is_the_pg_source_through_the_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(view, "_overlay", lambda s: OVERLAY)
    monkeypatch.setattr(view, "_pools", lambda s: _snapshot().pools)
    filters: dict[str, Any] = {"billing": ["metered", "subscription"], "sort": "pick"}
    probes = [_Fixed(_week(40.0))]
    old = view.collect(None, now=NOW, probes=probes, **filters)
    new = report.collect(view.PgLoadSource(None, now=NOW, probes=probes), **filters)
    assert view.to_json(old) == report.to_json(new)
    assert {r.label for r in old.availability.rows} == {"Codex", "Kimi", "Router"}


def test_host_modules_reexport_the_pure_names() -> None:
    assert hosts.HostRow is source.HostRow and hosts.HostsBlock is source.HostsBlock
    assert serving.ServingRow is source.ServingRow
    assert serving.ServingBlock is source.ServingBlock
    assert view.PoolBook is source.PoolBook and view.LoadView is report.LoadView
    assert view.fold_readings is report.fold_readings
    assert view.render is report.render and view.to_toon is report.to_toon
    assert plugin._interpret_query is actions._interpret_query
    assert plugin._row_matches is actions._row_matches
    assert issubclass(plugin.Load, LoadActions)


# ── actions ─────────────────────────────────────────────────────────────


class _Actions(LoadActions):
    def _source(self, call: Any, *, live: bool) -> source.LoadSource:
        call.asked.append(live)
        return call.source


def _call() -> Any:
    return SimpleNamespace(source=_Source(_snapshot()), asked=[])


def test_actions_answer_from_the_injected_source() -> None:
    call = _call()
    every = json.loads(_Actions().get(call, billing="all", format="json"))
    assert {r["label"] for r in every["availability"]["rows"]} == {
        "Codex",
        "Kimi",
        "Router",
    }
    assert _Actions().get(call).startswith("# LOAD ")
    found = _Actions().search(call, q="kimi", live=True, format="text")
    assert "Kimi" in found and "Codex" not in found
    coder = _Actions().search(call, q="need coder", format="text")
    assert "Kimi" in coder and "Codex" not in coder
    assert call.asked == [False, False, True, False] and call.source.calls == 4


def test_actions_refuse_a_bad_filter_before_reading() -> None:
    call = _call()
    with pytest.raises(DispatchError) as caught:
        _Actions().get(call, billing="bogus")
    assert caught.value.code == BAD_INPUT and call.source.calls == 0
    with pytest.raises(NotImplementedError, match="LoadActions"):
        LoadActions().get(call)


def test_match_rows_narrows_offerings_and_leaves_the_rest() -> None:
    data = report.collect(_Source(_snapshot()))
    assert actions.match_rows(data, ()) is data
    narrowed = actions.match_rows(data, ("kimi",))
    assert [r.label for r in narrowed.availability.rows] == ["Kimi"]
    assert narrowed.hosts is data.hosts
    assert narrowed.availability.raw_pools == data.availability.raw_pools


# ── command line ────────────────────────────────────────────────────────


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="demo")
    cli.add_arguments(parser)
    return parser


def test_cli_options_parse_split_and_default() -> None:
    args = _parser().parse_args(
        [
            "--toon",
            "--billing",
            "metered,subscription",
            "--group",
            "plan",
            "--group",
            "code",
            "--exclude-vendor",
            "openai",
            "--sort",
            "pick",
            "--live",
        ]
    )
    assert cli.parse_options(args) == cli.LoadOptions(
        billing=["metered", "subscription"],
        include_all=False,
        groups=["plan", "code"],
        exclude_vendors=["openai"],
        sort="pick",
        live=True,
        format="toon",
    )
    bare = cli.parse_options(argparse.Namespace())
    assert bare == cli.LoadOptions(None, False, None, None, "cleverness", False, "text")
    assert set(bare.filters()) == {
        "billing",
        "include_all",
        "groups",
        "exclude_vendors",
        "sort",
    }


def test_cli_run_prints_one_report_and_refuses_before_collecting(
    capsys: pytest.CaptureFixture[str],
) -> None:
    src = _Source(_snapshot())

    def collect(options: cli.LoadOptions) -> report.LoadView:
        return report.collect(src, **options.filters())

    cli.run(_parser().parse_args(["--json", "--all"]), collect, prog="demo")
    out = json.loads(capsys.readouterr().out)
    assert out["generated_at"] == NOW.isoformat()
    assert len(out["availability"]["rows"]) == 3
    cli.run(_parser().parse_args([]), collect, prog="demo")
    assert capsys.readouterr().out.startswith("LOAD  2026-12-09 12:00Z")
    with pytest.raises(SystemExit) as exc:
        cli.run(argparse.Namespace(billing=["owned"]), collect, prog="demo")
    assert exc.value.code == 2 and src.calls == 2
    assert capsys.readouterr().err.startswith("demo: unknown billing class owned")


# ── the modules that move stay free of the host ─────────────────────────

_PURE = ("source", "view", "actions", "cli")
_PURE_DEPS = {
    f"precis_load.{name}"
    for name in (
        "actions",
        "probes.agy",
        "availability",
        "catalog",
        "probes.codex",
        "probes.devin",
        "probes.kimi",
        "overlay",
        "pick",
        "policy",
        "pools",
        "readings",
        "view",
        "source",
    )
}


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path.name}: relative import"
            module = node.module or ""
            if module in {"precis_load", "pydantic"}:
                found |= {f"{module}.{alias.name}" for alias in node.names}
            else:
                found.add(module)
    return found


@pytest.mark.parametrize("name", _PURE)
def test_pure_load_modules_import_only_the_database_free_contract(name: str) -> None:
    path = Path(source.__file__).with_name(f"{name}.py")
    for module in sorted(_imports(path)):
        top = module.split(".")[0]
        if top == "precis_load":
            assert module in _PURE_DEPS, f"{name}.py imports {module}"
        elif name == "actions" and top == "pydantic":
            # Dispatch 1.3 uses BaseModel requests and Field metadata for help.
            assert module in {"pydantic.BaseModel", "pydantic.Field"}, (
                f"{name}.py imports {module}"
            )
        else:
            assert top == "mcp_dispatch" or top in sys.stdlib_module_names, (
                f"{name}.py imports {module}"
            )
