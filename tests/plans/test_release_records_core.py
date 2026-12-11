"""Release records and old-layout refusals on a completed copy."""

from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis import content as content_api
from precis import jobapi, settings
from precis.plans import release
from precis.store import Store
from precis.testing.content import (
    ACTOR,
    copied_ledger,
    forbid_old_doors,
    old_tables_renamed,
    register_type,
    registry_rows,
)
from precis.testing.jobrun import seed_actor
from precis.todocore import read
from precis.workers.job_types import (
    release_carry,
    release_confirm,
    release_merge_back,
    release_poll,
)

pytestmark = pytest.mark.db
CUT = "a" * 40
HEAD = "b" * 40
WHEN = datetime(2026, 12, 10, 12, tzinfo=UTC)
STAMP = "2026-12-10T12:00:00Z"


@pytest.fixture
def copied(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Content:
    if "todo" not in registry_rows(content_db):
        register_type(content_db, type="todo", code="td")
    seed_actor(content_db, jobapi.WORKER_ACTOR)
    copied_ledger(content_db)
    old_tables_renamed(content_db)
    forbid_old_doors(store, monkeypatch)
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(content_db))
    monkeypatch.setattr(content_api, "_configured_embedder", lambda connection: None)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "todo")
    monkeypatch.delenv("PRECIS_JOB_RUN", raising=False)
    settings.invalidate()
    return Content(content_db, actor=ACTOR)


def test_release_record_lifecycle(store: Store, copied: Content) -> None:
    root = copied.put(
        "todo", title="release pass", tags=["plan-root"], data={"keep": 1}
    )
    gate = copied.put(
        "todo", parent=root.id, title="gate", data={"gate": {"kind": "tests-green"}}
    )
    rng = f"old..{CUT[:12]}"
    notes = release.record_cut(
        store, gate.id, "r7", CUT, rng, host="builder", repo="o/r", now=WHEN
    )
    assert any("stood down" in line for line in notes)
    assert read.value(copied.get(root.id)[0], "release") == {
        "rN": "r7",
        "sha": CUT,
        "range": rng,
        "repo": "o/r",
        "host": "builder",
        "cut_at": STAMP,
    }

    release.mark_deploy_started(store, gate.id, now=WHEN)
    release.record_head(store, gate.id, HEAD, now=WHEN)
    record = read.value(copied.get(root.id)[0], "release")
    assert record == {
        "rN": "r7",
        "sha": HEAD,
        "range": f"old..{HEAD[:12]}",
        "repo": "o/r",
        "host": "builder",
        "cut_at": STAMP,
        "head_at": STAMP,
        "cut_sha": CUT,
        "cut_range": rng,
        "deploy_started_at": STAMP,
    }
    release.clear_deploy_started(store, gate.id)
    del record["deploy_started_at"]
    assert release.release_of(store, gate.id) == record
    assert "nothing to clear" in release.clear_deploy_started(store, gate.id)

    release.record_round(store, {"n": 7, "state": "deployed", "deploy": {"sha": HEAD}})
    release.record_confirm(store, gate.id, HEAD, "workers checked", now=WHEN)
    assert release.read_round(store) == {
        "n": 7,
        "state": "confirmed",
        "state_at": STAMP,
        "deploy": {"sha": HEAD, "confirmed_at": STAMP, "evidence": "workers checked"},
    }
    assert copied.get(root.id)[0].data == {
        "keep": 1,
        "release": {
            **record,
            "confirmed": {"sha": HEAD, "at": STAMP, "evidence": "workers checked"},
        },
    }
    assert release.record_confirm(store, gate.id, HEAD, "new evidence") == []
    assert copied.get(gate.id)[0].data == gate.data


def test_head_reads_the_release_after_locking(
    store: Store, copied: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = copied.put(
        "todo", title="release pass", data={"release": {"rN": "r7", "sha": CUT}}
    )
    lock = Content.lock

    def lock_after_deploy(self: Content, ids: list[int], *, wait: bool) -> list[int]:
        assert ids == [root.id] and wait
        locked = lock(self, ids, wait=wait)
        # Model a deploy that committed its marker while the restamp waited.
        self.edit(
            root.id,
            data={"release": {"rN": "r7", "sha": CUT, "deploy_started_at": STAMP}},
        )
        return locked

    monkeypatch.setattr(Content, "lock", lock_after_deploy)
    release.record_head(store, root.id, HEAD)
    record = release.release_of(store, root.id)
    assert record is not None
    assert (record["sha"], record["deploy_started_at"]) == (HEAD, STAMP)


def test_confirm_reads_the_deploy_written_after_the_round_was_cached(
    store: Store, copied: Content, content_db: psycopg.Connection[Any]
) -> None:
    root = copied.put("todo", data={"release": {"rN": "r7", "sha": HEAD}})
    cut = {"n": 7, "state": "cut"}
    release.record_round(store, cut)
    assert release.read_round(store) == cut

    # scripts/round publishes the deploy without touching the worker's cache.
    deploy = {"sha": HEAD, "evidence": "from the script"}
    deployed = {"n": 7, "state": "deployed", "deploy": deploy}
    content_db.execute(
        "UPDATE app_settings SET value = %s WHERE key = %s",
        (json.dumps(deployed), release.ROUND_KEY),
    )
    release.record_confirm(store, root.id, HEAD, "from the worker", now=WHEN)
    row = release.read_round(store)
    assert row is not None and row["state"] == "confirmed"
    assert row["deploy"] == {**deploy, "confirmed_at": STAMP}


def test_failed_root_edit_rolls_back_round_confirmation(
    store: Store, copied: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = copied.put(
        "todo", title="release pass", data={"release": {"rN": "r7", "sha": HEAD}}
    )
    deployed = {"n": 7, "state": "deployed", "deploy": {"sha": HEAD}}
    release.record_round(store, deployed)

    def failed_edit(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("root edit failed")

    monkeypatch.setattr(Content, "edit", failed_edit)
    with pytest.raises(RuntimeError, match="root edit failed"):
        release.record_confirm(store, root.id, HEAD, "workers checked", now=WHEN)
    settings.invalidate(release.ROUND_KEY)
    assert release.read_round(store) == deployed
    assert copied.get(root.id)[0].data == root.data


@pytest.mark.parametrize("enabled", ["todo", "memory"])
def test_legacy_operations_refuse_before_access(
    store: Store, copied: Content, monkeypatch: pytest.MonkeyPatch, enabled: str
) -> None:
    root = copied.put("todo", title="untouched pass")
    monkeypatch.setenv("PRECIS_CORE_KINDS", enabled)
    with pytest.raises(
        release.ReleaseLayoutError, match="release_target_of stood down"
    ):
        release.release_target_of(store, root.id)
    with pytest.raises(release.ReleaseLayoutError, match="plan node scan stood down"):
        release._plan_nodes(store, root.id)
    with pytest.raises(release.ReleaseLayoutError, match="live_deploy_job stood down"):
        release.live_deploy_job(store)
    with pytest.raises(release.ReleaseLayoutError, match="ci_rerun_fired stood down"):
        release.ci_rerun_fired(store, "run")
    ok, reason = release.may_release(store, "cut")
    assert not ok and "stood down" in reason
    with pytest.raises(release.ReleaseLayoutError, match="release_poll stood down"):
        release_poll.run_pass(store)
    refusal = release_confirm.validate_submit(store, params={"todo_id": root.id})
    assert refusal and "release_confirm stood down" in refusal
    with pytest.raises(release.ReleaseLayoutError, match="release_confirm stood down"):
        release_confirm.poll(SimpleNamespace(store=store), {"phase": "probe"})
    with pytest.raises(release.ReleaseLayoutError, match="release_carry stood down"):
        release_carry.carry(store, root.id, Path("."))
    with pytest.raises(
        release.ReleaseLayoutError, match="release_merge_back stood down"
    ):
        release_merge_back.merge_back(store, root.id, Path("."))
    if enabled == "memory":
        with pytest.raises(release.ReleaseLayoutError, match="require todo"):
            release.record_cut(store, root.id, "r7", CUT, CUT[:12])
    assert copied.get(root.id)[0].data == root.data
