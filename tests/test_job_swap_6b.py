"""Garden progress and bulk entry caches survive run completion and retention."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Record

from precis import alerts, jobapi, jobrun, liveness
from precis.content import bind
from precis.graph.garden import candidates, runner, service
from precis.graph.garden import state as garden_state
from precis.store import Store
from precis.testing import jobrun as fixtures
from precis.testing.content import register_type, registry_rows
from precis.workers.executors import claude_inproc
from precis.workers.executors._context import DispatchContext
from precis.workers.job_types import JobTypeSpec, graph_garden, pourbaix_bulk
from precis_dft import pourbaix_bulk as engine

job_run_enabled = fixtures.job_run_enabled
job_store_connection = fixtures.job_store_connection
pytestmark = [pytest.mark.db, pytest.mark.usefixtures("job_run_enabled")]
HOLDER = jobrun.Holder("test-worker", "worker", "first")
ENTRIES = [{"entry_id": "entry-a", "energy": -1.0}]
VERSION = "test-version"


@pytest.fixture(autouse=True)
def worker_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        liveness, "worker_identity", lambda: (HOLDER.boot, HOLDER.process, HOLDER.host)
    )
    monkeypatch.setattr(alerts, "raise_alert", Mock())
    monkeypatch.setattr(alerts, "resolve_alert_by_fingerprint", Mock())


@pytest.fixture
def parent(job_store_connection: psycopg.Connection[Any]) -> int:
    conn = job_store_connection
    if "todo" not in registry_rows(conn):
        register_type(conn, type="todo", code="td")
    record = bind(conn, actor=jobapi.WORKER_ACTOR).put("todo", title="Scan")
    conn.commit()
    return record.id


def _dispatch(
    store: Store,
    conn: psycopg.Connection[Any],
    parent: int,
    spec: JobTypeSpec,
    params: dict[str, Any],
) -> DispatchContext:
    number, created = jobrun.put(
        conn,
        spec.name,
        "claude_inproc",
        jobapi.WORKER_ACTOR,
        parent=parent,
        params=params,
    )
    assert created
    run = jobrun.take(conn, number, HOLDER, timedelta(minutes=5))
    assert run is not None
    conn.commit()
    ctx = claude_inproc._build_dispatch_context(
        store, number, spec.name, jobapi.run_meta(run)
    )
    assert spec.dispatch is not None
    spec.dispatch(ctx, spec)
    current = jobrun.get(conn, number)
    assert current is not None and current.state == "running"
    return ctx


def _cache_records(conn: psycopg.Connection[Any]) -> list[Record]:
    records = bind(conn, actor=jobapi.WORKER_ACTOR).find(
        types="job_result", where={"kind": "pathway.pourbaix_entries"}
    )
    assert isinstance(records, list)
    return records


def test_missing_state_starts_fresh(store: Store) -> None:
    assert service.saved_cursors(store) == {}
    assert (
        service.detector_skip_streaks(
            store, detectors=["slow"], skipped=[], not_checked={"slow": "unavailable"}
        )
        == {}
    )
    assert service.detector_skip_streaks(
        store, detectors=["slow"], skipped=["slow"], not_checked={}
    ) == {"slow": 1}
    assert (
        pourbaix_bulk.find_cached_entries(store, pourbaix_bulk.cache_key("Cu", VERSION))
        is None
    )


@pytest.mark.parametrize("terminal", ["succeeded", "failed"])
def test_garden_dispatch_overwrites_progress_before_finish(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    monkeypatch: pytest.MonkeyPatch,
    terminal: str,
) -> None:
    conn = job_store_connection
    monkeypatch.setattr(service, "graph_garden_enabled", lambda _: True)
    monkeypatch.setattr(service, "cooling_active", lambda _: False)
    monkeypatch.setattr(graph_garden, "_try_build_embedder", lambda _: None)
    monkeypatch.setattr(candidates, "detectors_for", lambda _: ["slow"])
    monkeypatch.setattr(store, "fetch_refs_by_ids", lambda *a, **k: {})
    tick = Mock()
    monkeypatch.setattr(runner, "run_garden_tick", tick)
    stale = "compact:restated:999999999:page"
    garden_state.save(
        bind(conn, actor=jobapi.WORKER_ACTOR), cursors={stale: 4, "other": 13}
    )
    conn.commit()
    for cursor, streak in ((9, 1), (0, 2)):
        tick.return_value = runner.GardenOutcome(
            cursors={"scan": cursor}, skipped_detectors=["slow"]
        )
        ctx = _dispatch(store, conn, parent, graph_garden.SPEC, {"consume": False})
        expected = {"scan": cursor, "other": 13}
        assert service.saved_cursors(store) == expected
        content = bind(conn, actor=jobapi.WORKER_ACTOR)
        assert garden_state.load(content) == (expected, {"slow": streak})
        assert content.states("garden.cursor", id=None, prefix=True) == {
            "garden.cursor.scan": cursor,
            "garden.cursor.other": 13,
        }
        assert content.states("garden.skip", id=None, prefix=True) == {
            "garden.skip.slow": streak
        }
        assert service.detector_skip_streaks(
            store,
            detectors=["slow"],
            skipped=[],
            not_checked={"slow": "unavailable"},
            job_id=ctx.ref_id,
        ) == {"slow": streak}
        if streak == 2:
            assert tick.call_args.kwargs["cursors"] == {"scan": 9, "other": 13}
        ctx.set_status(terminal)
    assert service.saved_cursors(store) == {"scan": 0, "other": 13}
    conn.commit()
    assert (
        jobrun.sweep(
            conn, datetime.now(UTC) + timedelta(seconds=1), jobapi.WORKER_ACTOR
        )
        == 2
    )
    conn.commit()
    assert garden_state.load(bind(conn, actor=jobapi.WORKER_ACTOR)) == (
        {"scan": 0, "other": 13},
        {"slow": 2},
    )


@pytest.fixture
def bulk_stub(store: Store, monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(pourbaix_bulk, "find_spec", lambda _: object())
    monkeypatch.setattr(pourbaix_bulk, "_api_key", lambda: "test-key")
    monkeypatch.setattr(pourbaix_bulk, "MP_VERSION", lambda _: VERSION)
    fetch = Mock(return_value=ENTRIES)
    monkeypatch.setattr(pourbaix_bulk, "MP_FETCH", fetch)
    monkeypatch.setattr(
        pourbaix_bulk, "_resolve_candidate", lambda *a: SimpleNamespace(id=42)
    )
    monkeypatch.setattr(store, "structure_load", lambda _: (None, {}))
    monkeypatch.setattr(pourbaix_bulk, "_candidate_ops", lambda *a: None)
    monkeypatch.setattr(
        pourbaix_bulk,
        "host_composition",
        lambda *a: pourbaix_bulk.HostComposition("ops", {"Cu": 1}, {}, {"Cu": 1}),
    )
    monkeypatch.setattr(engine, "entries_to_json", lambda entries: entries)
    monkeypatch.setattr(engine, "entries_from_json", lambda entries: entries)
    monkeypatch.setattr(
        engine, "verdict", lambda *a, **k: {"basis": {}, "text": "Computed"}
    )
    return fetch


@pytest.mark.parametrize("terminal", ["succeeded", "failed"])
def test_bulk_cache_is_unparented_reused_and_survives_retention(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    bulk_stub: Mock,
    terminal: str,
) -> None:
    conn = job_store_connection
    params = {"candidate_ref": 42, "point": {"U_RHE": 0, "pH": 7}}
    key = pourbaix_bulk.cache_key("Cu", VERSION)
    state_key = f"pathway.pourbaix.{key}"
    first = _dispatch(store, conn, parent, pourbaix_bulk.SPEC, params)
    [record] = _cache_records(conn)
    assert record.root is None and record.parent is None
    assert record.data == {
        "kind": "pathway.pourbaix_entries",
        "anchor_key": key,
        "run": first.ref_id,
        "entries": ENTRIES,
    }
    content = bind(conn, actor=jobapi.WORKER_ACTOR)
    assert content.states(state_key, id=None) == {
        state_key: {"run": first.ref_id, "record": record.id}
    }
    assert pourbaix_bulk.find_cached_entries(store, key) == (first.ref_id, ENTRIES)
    run = jobrun.get(conn, first.ref_id)
    assert run is not None and pourbaix_bulk.CACHE_META_KEY not in run.data
    first.set_status(terminal)
    second = _dispatch(store, conn, parent, pourbaix_bulk.SPEC, params)
    assert [r.id for r in _cache_records(conn)] == [record.id]
    bulk_stub.assert_called_once_with("test-key", "Cu")
    second.set_status("succeeded")
    conn.commit()
    assert (
        jobrun.sweep(
            conn, datetime.now(UTC) + timedelta(seconds=1), jobapi.WORKER_ACTOR
        )
        == 2
    )
    conn.commit()
    assert pourbaix_bulk.find_cached_entries(store, key) == (first.ref_id, ENTRIES)

    # A missing pointer target triggers a fresh fetch; the record nothing
    # points at is left alone.
    content.state(None, state_key, {"run": first.ref_id, "record": 999999999})
    conn.commit()
    assert pourbaix_bulk.find_cached_entries(store, key) is None
    third = _dispatch(store, conn, parent, pourbaix_bulk.SPEC, params)
    records = _cache_records(conn)
    assert len(records) == 2 and record.id in {r.id for r in records}
    assert bulk_stub.call_count == 2
    [replacement] = [r for r in records if r.id != record.id]
    assert replacement.root is None and replacement.parent is None
    assert content.states(state_key) == {
        state_key: {"run": third.ref_id, "record": replacement.id}
    }
    assert pourbaix_bulk.find_cached_entries(store, key) == (third.ref_id, ENTRIES)
    third.set_status("succeeded")


def test_bulk_refetch_retires_the_record_the_state_left(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    bulk_stub: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    params = {"candidate_ref": 42, "point": {"U_RHE": 0, "pH": 7}}
    key = pourbaix_bulk.cache_key("Cu", VERSION)
    state_key = f"pathway.pourbaix.{key}"
    first = _dispatch(store, conn, parent, pourbaix_bulk.SPEC, params)
    [old] = _cache_records(conn)
    first.set_status("succeeded")
    # A second fetch while the first record is still live (a lost race).
    monkeypatch.setattr(pourbaix_bulk, "find_cached_entries", lambda *a: None)
    second = _dispatch(store, conn, parent, pourbaix_bulk.SPEC, params)
    second.set_status("succeeded")
    conn.commit()
    assert bulk_stub.call_count == 2
    content = bind(conn, actor=jobapi.WORKER_ACTOR)
    pointer = content.states(state_key, id=None)[state_key]
    assert pointer["run"] == second.ref_id and pointer["record"] != old.id
    [retired] = content.get(old.id, follow=False)
    assert retired.retired_at is not None
    assert retired.replaced_by == pointer["record"]
    [live] = content.get(pointer["record"], follow=False)
    assert live.retired_at is None
    assert isinstance(live.data, dict) and live.data["entries"] == ENTRIES


@pytest.mark.parametrize("entries", [None, {}, "invalid"])
def test_bulk_cache_without_entry_list_is_a_miss(
    store: Store, job_store_connection: psycopg.Connection[Any], entries: Any
) -> None:
    conn = job_store_connection
    key = pourbaix_bulk.cache_key("Cu", VERSION)
    content = bind(conn, actor=jobapi.WORKER_ACTOR)
    record = content.put(
        "job_result", data={"kind": "pathway.pourbaix_entries", "entries": entries}
    )
    content.state(None, f"pathway.pourbaix.{key}", {"run": 7, "record": record.id})
    conn.commit()
    assert pourbaix_bulk.find_cached_entries(store, key) is None


def test_only_garden_state_module_names_installation_keys() -> None:
    root = Path(__file__).resolve().parents[1] / "src/precis"
    state_path = root / "graph/garden/state.py"
    paths = [
        *(root / "graph/garden").rglob("*.py"),
        root / "workers/job_types/graph_garden.py",
    ]
    owners = {
        path
        for path in paths
        if any(
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value.startswith("garden.")
            # The proposal ledger's version tag is not an installation key.
            and node.value != "garden.v1"
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    }
    assert owners == {state_path}
