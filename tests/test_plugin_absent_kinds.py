"""precis-mcp stands without the pcb and se plugins (the split, 2026-12-05).

Four things the core must hold when a plugin's kind is not installed but its
rows, tables and ledger entries are in the database:

1. a ``get`` of a thing whose kind has no handler answers with the title and
   ``kind not installed on this server; data intact``, not an error;
2. job rows whose ``job_type`` has no installed spec are not claimed, and the
   process says so once;
3. the migrator starts cleanly against a database that holds the applied
   migrations and tables of a plugin that is not installed;
4. the fresh-database baseline loads without any plugin.

Plus the seams the core uses to ask an installed plugin for something:
``kind_hook`` / ``iter_kind_hooks`` and ``Store.attach_ops``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import psycopg
import pytest

from precis.config import PrecisConfig
from precis.dispatch import boot, iter_kind_hooks, kind_hook
from precis.runtime import PrecisRuntime
from precis.runtime.dispatch import KIND_NOT_INSTALLED_NOTE
from precis.store import Migrator, Store
from precis.store.migrate import MigrationSource
from precis.store.types import Tag
from precis.workers.executors import _common
from precis.workers.executors._common import claim_executor_jobs
from tests.conftest import MIGRATIONS_DIR, _active_dsn

# ── 1. a get on a kind nobody serves ─────────────────────────────────────


def _runtime(store: Store) -> PrecisRuntime:
    from precis.embedder import make_embedder

    embedder = make_embedder("mock", dim=store.embedding_dim())
    return PrecisRuntime(
        config=PrecisConfig(), hub=boot(store=store, embedder=embedder)
    )


def test_get_of_a_ref_of_an_uninstalled_kind_answers_with_title_and_note(
    store: Store,
) -> None:
    ref = store.insert_ref(kind="pcb", slug="split-board", title="Sensor board\nrev A")
    rt = _runtime(store)
    assert rt.hub.handler_for("pcb") is None, "the core serves no pcb kind"
    for ident in ("split-board", ref.id, f"pb{ref.id}"):
        out = rt.dispatch("get", {"kind": "pcb", "id": ident})
        assert "[error" not in out, out
        assert "Sensor board" in out
        assert KIND_NOT_INSTALLED_NOTE in out
        assert "data intact" in out


def test_get_of_a_missing_ref_of_an_uninstalled_kind_is_still_an_error(
    store: Store,
) -> None:
    out = _runtime(store).dispatch("get", {"kind": "pcb", "id": "no-such-board"})
    assert "[error" in out


def test_a_gated_off_kind_keeps_its_own_refusal(store: Store) -> None:
    """A kind the hub holds a verdict for (installed but disabled, or whose
    plugin failed to import) is not 'not installed': the specific refusal
    stays."""
    store.insert_ref(kind="pcb", slug="gated-board", title="Gated")
    rt = _runtime(store)
    from precis.kind_gate import Loadability

    rt.hub.loadabilities["pcb"] = Loadability(
        kind="pcb", loaded=False, reason="plugin failed to import: boom"
    )
    out = rt.dispatch("get", {"kind": "pcb", "id": "gated-board"})
    assert KIND_NOT_INSTALLED_NOTE not in out
    assert "[error" in out


# ── 2. job rows of a type nobody serves ──────────────────────────────────


def _real_installed_job_types() -> list[str]:
    from precis.workers.job_types import known_job_types

    return known_job_types()


def _queue_job(store: Store, *, executor: str, job_type: str | None) -> int:
    meta: dict[str, Any] = {"executor": executor, "params": {}}
    if job_type is not None:
        meta["job_type"] = job_type
    ref = store.insert_ref(kind="job", slug=None, title=f"job {job_type}", meta=meta)
    store.add_tag(
        ref.id, Tag.closed("STATUS", "queued"), set_by="agent", replace_prefix=True
    )
    return int(ref.id)


def _claimed_ids(store: Store, executor: str) -> list[int]:
    with store.pool.connection() as conn:
        rows = claim_executor_jobs(conn, executor=executor, limit=50)
        conn.rollback()
    return [r[0] for r in rows]


def test_job_of_an_uninstalled_type_is_not_claimed_and_is_left_queued(
    store: Store, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_common, "installed_job_types", _real_installed_job_types)
    ex = "test_absent_job_type"
    orphan = _queue_job(store, executor=ex, job_type="pcb_place")
    known = _queue_job(store, executor=ex, job_type="embed_batch")
    untyped = _queue_job(store, executor=ex, job_type=None)
    _common._UNINSTALLED_NOTED_AT = None
    with caplog.at_level("INFO", logger=_common.log.name):
        first = _claimed_ids(store, ex)
        second = _claimed_ids(store, ex)
    assert orphan not in first and orphan not in second
    assert known in first and untyped in first
    # one status line, naming the type and its row count, not one per pass
    lines = [
        r.getMessage() for r in caplog.records if "no installed spec" in r.getMessage()
    ]
    assert len(lines) == 1, lines
    assert "pcb_place x1" in lines[0]
    # the row itself is untouched: still queued, never failed, no lease
    with store.pool.connection() as conn:
        status = conn.execute(
            "SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
            "WHERE rt.ref_id = %s AND t.namespace = 'STATUS'",
            (orphan,),
        ).fetchall()
    assert [r[0] for r in status] == ["queued"]


def test_the_row_becomes_claimable_when_its_type_is_installed(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = "test_absent_job_type_installed"
    monkeypatch.setattr(_common, "installed_job_types", _real_installed_job_types)
    orphan = _queue_job(store, executor=ex, job_type="plugin_only_type")
    assert orphan not in _claimed_ids(store, ex)
    from precis.workers import job_types

    monkeypatch.setattr(
        job_types, "known_job_types", lambda: ["plugin_only_type", "embed_batch"]
    )
    assert orphan in _claimed_ids(store, ex)


# ── 3 + 4. the migrator and the baseline ─────────────────────────────────


def _plugin_dir(tmp_path: Path) -> Path:
    d = tmp_path / "absent_plugin_migrations"
    d.mkdir()
    (d / "0001_things.sql").write_text(
        "CREATE TABLE absent_plugin_things (id int PRIMARY KEY, note text);\n"
        "INSERT INTO absent_plugin_things VALUES (1, 'kept');\n",
        encoding="utf-8",
    )
    (d / "0002_more.sql").write_text(
        "ALTER TABLE absent_plugin_things ADD COLUMN extra text;\n", encoding="utf-8"
    )
    return d


def test_migrator_starts_clean_when_a_plugins_migrations_are_applied_but_not_installed(
    fresh_db: str, tmp_path: Path
) -> None:
    dsn = fresh_db
    plugin = MigrationSource("absent_plugin", _plugin_dir(tmp_path))
    core = MigrationSource("precis", MIGRATIONS_DIR)

    with_plugin = Migrator(dsn, [core, plugin])
    with_plugin.apply_all()
    try:
        assert ("absent_plugin", "0002_more") in with_plugin.applied_versions()

        # The plugin is uninstalled: the migrator only knows the core.
        without = Migrator(dsn, [core])
        assert without.pending() == []
        status = without.schema_status()
        assert status.pending == [] and status.ahead == []
        assert without.apply_all() == []
        # ... its ledger rows and its tables are untouched
        assert ("absent_plugin", "0001_things") in without.applied_versions()
        with psycopg.connect(dsn) as conn:
            rows = conn.execute("SELECT id, note FROM absent_plugin_things").fetchall()
        assert rows == [(1, "kept")]

        # ... and reinstalling it later finds nothing to do
        assert Migrator(dsn, [core, plugin]).pending() == []
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("DROP TABLE IF EXISTS absent_plugin_things")
            conn.execute("DELETE FROM _migrations WHERE plugin = 'absent_plugin'")


def test_fresh_database_baseline_loads_with_no_plugin(fresh_db: str) -> None:
    from precis.store.schema_dump import baseline_path

    baseline = baseline_path(MIGRATIONS_DIR)
    assert baseline is not None and baseline.exists()
    core = MigrationSource("precis", MIGRATIONS_DIR)
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS vault CASCADE")  # the chain creates it
    migrator = Migrator(fresh_db, [core], baseline=baseline)
    migrator.apply_all()
    assert migrator.pending() == []
    with psycopg.connect(fresh_db) as conn:
        pcb_tables = conn.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = 'pcb_nets'"
        ).fetchone()
    # the sealed core migrations (and so the baseline) still create the pcb
    # tables: the data model stays, only the code left
    assert pcb_tables == (1,)
    assert _active_dsn()  # the fixture's own database is still the active one


# ── the seams ────────────────────────────────────────────────────────────


class _FakeHandler:
    @staticmethod
    def a_hook(x: int) -> int:
        return x + 1

    @staticmethod
    def evaluators() -> dict[str, Any]:
        return {"t": lambda: None}


def test_kind_hook_is_none_when_no_plugin_serves_the_kind() -> None:
    assert kind_hook("pcb", "checklist_bridge") is None
    assert iter_kind_hooks("auto_check_evaluators") == [] or all(
        kind not in ("pcb", "se")
        for kind, _ in iter_kind_hooks("auto_check_evaluators")
    )


def test_kind_hook_finds_a_static_method_on_an_installed_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis import dispatch

    monkeypatch.setattr(
        dispatch,
        "plugin_handler_class",
        lambda kind: _FakeHandler if kind == "fakekind" else None,
    )
    hook = kind_hook("fakekind", "a_hook")
    assert hook is not None and hook(1) == 2
    assert kind_hook("fakekind", "missing") is None
    assert kind_hook("other", "a_hook") is None


def test_bridge_for_an_uninstalled_kind_is_none_and_memory_is_the_cores() -> None:
    from precis.checklist.status import bridge_for

    assert bridge_for("pcb") is None
    assert bridge_for("memory") is not None


def test_drc_clean_gate_stays_closed_without_the_pcb_kind(store: Store) -> None:
    from datetime import UTC, datetime

    from precis.plans import gates

    ref = store.insert_ref(kind="pcb", slug="gate-board", title="Gate board")
    verdict = gates._drc_clean(
        store, {"board": "gate-board"}, todo_id=1, now=datetime.now(UTC)
    )
    assert verdict.open is False
    assert "not installed" in verdict.why
    assert ref.id


def test_evaluators_merge_in_what_installed_kinds_contribute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis import dispatch
    from precis.workers import auto_check_evaluators as ev

    monkeypatch.setattr(
        dispatch,
        "iter_kind_hooks",
        lambda name, hub=None: [("fakekind", _FakeHandler.evaluators)],
    )
    merged = ev.evaluators()
    assert "t" in merged and "time_past" in merged
    assert "t" not in ev.REGISTRY


def test_attach_ops_adds_plugin_operations_and_refuses_a_clash() -> None:
    class Mixin:
        def pcb_example(self) -> str:
            return "ok"

        def _helper(self) -> int:
            return 2

    class Clash:
        def get_ref(self) -> None:  # a core Store method
            return None

    class Unprefixed:
        def other_name(self) -> None:
            return None

    try:
        names = Store.attach_ops(Mixin, prefix="pcb_")
        assert names == ["_helper", "pcb_example"]
        assert Store.attach_ops(Mixin, prefix="pcb_") == names  # idempotent
        assert Store.pcb_example(object.__new__(Store)) == "ok"  # type: ignore[attr-defined]
        with pytest.raises(TypeError, match="clashes"):
            Store.attach_ops(Clash)
        with pytest.raises(TypeError, match="must start with"):
            Store.attach_ops(Unprefixed, prefix="pcb_")
    finally:
        for n in ("pcb_example", "_helper"):
            if n in vars(Store):
                delattr(Store, n)
        getattr(Store, "_attached_ops", {}).clear()
