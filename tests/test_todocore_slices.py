"""Slice todo reads and outcomes with every old content door poisoned."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from mcp_dispatch_pg import Content

from precis import jobapi
from precis.plans import templates
from precis.store import Store
from precis.todocore import read, write
from precis.workers import _mint
from precis.workers.job_types import get_job_type
from precis.workers.job_types import run_slice as run
from tests.test_todocore_tick_writes import content as content
from tests.test_todocore_tick_writes import tick_core as tick_core


@pytest.fixture
def slices(tick_core: Any) -> Any:
    env = tick_core
    original = env.core.put.side_effect

    def put(type: str, **kwargs: Any) -> Any:
        row = original(type, **kwargs)
        row.edited_at = None
        return row

    env.core.put.side_effect = put

    def find(**kwargs: Any) -> list[Any]:
        rows = [r for r in env.rows.values() if r.type == kwargs.get("types")]
        for key in ("under", "parent"):
            if key in kwargs:
                rows = [
                    r
                    for r in rows
                    if getattr(r, "root" if key == "under" else "parent") == kwargs[key]
                ]
        rows = [r for r in rows if r.retired_at is None or kwargs.get("retired")]
        for key, value in kwargs.get("where", {}).items():
            rows = [r for r in rows if r.data.get(key) == value]
        return rows[kwargs.get("offset", 0) :][: kwargs.get("limit", 1000)]

    env.core.find.side_effect = find
    env.core.lock = Mock()
    env.core.links = Mock(return_value=[])
    env.store.recent_refs = Mock(side_effect=AssertionError("old children read"))
    env.store.links_for = Mock(side_effect=AssertionError("old links read"))
    return env


def test_core_todo_fields_tags_body_and_fractional_brief(slices: Any) -> None:
    env = slices
    row = env.core.put(
        "todo", title="task", text="body", tags=["STATUS:open", "repo:sample"]
    )
    row.state[read.ATTEMPT_KEY] = 2
    env.core.put("todo_comment", under=row.id, text="brief: earlier").pos = 0.1
    env.core.put("todo_comment", under=row.id, text="brief: later").pos = 0.2
    env.core.put("todo_comment", under=row.id, text="handoff: failed").pos = 0.3
    assert run._todo_ref(env.store, row.id).title == "task"
    assert run._todo_status(env.store, row.id) == "open"
    assert run._brief_parts(env.store, row.id) == ("body", "brief: later", 0.2)
    assert run.slice_repos(env.store, row.id) == ["sample"]
    assert "attempt:2" in run._open_tag_values(env.store, row.id)
    assert run._todo_ref(env.store, 999) is None
    row.retired_at = env.now
    assert run._todo_ref(env.store, row.id) is None


def test_core_stamp_comment_and_attempt_outcome(slices: Any) -> None:
    env = slices
    row = env.core.put(
        "todo",
        tags=["STATUS:doing", "claimed-by:lane-test"],
        data={"pending_land": {"head": "old"}},
    )
    row.state[read.ATTEMPT_KEY] = 4
    run._stamp_todo(
        env.store,
        row.id,
        {
            "pending_land": None,
            "dispatch": {"ready": True},
            "build_ref": {"head": "new"},
        },
    )
    run._append_comment(env.store, row.id, "handoff: result", job_id=11)
    assert run.release_todo(env.store, row.id, "test") == 5
    assert row.tags == ["STATUS:open"]
    assert row.state[read.ATTEMPT_KEY] == 5
    assert row.state[read.STATE_KEYS["dispatch"]] == {"ready": True}
    assert "pending_land" not in row.data
    assert row.data["build_ref"] == {"head": "new"}
    piece = next(r for r in env.rows.values() if r.type == "todo_comment")
    assert piece.text == "handoff: result"
    assert piece.data[run.HANDOFF_JOB_KEY] == 11
    env.core.lock.assert_called_once_with([row.id], wait=True)
    assert write.burn_attempt(env.connection, row.id) == 6
    assert not any(t.startswith("attempt:") for t in row.tags)


@pytest.mark.parametrize("status", ["won't-do", "auto-timeout", "done"])
def test_core_terminal_ruling_drops_lease_and_keeps_status(
    slices: Any, status: str
) -> None:
    env = slices
    row = env.core.put("todo", tags=[f"STATUS:{status}", "claimed-by:lane-test"])
    assert run.release_todo(env.store, row.id, "test") is None
    run.unclaim_todo(env.store, row.id, "test")
    run.close_todo(env.store, row.id, "test")
    assert row.tags == [f"STATUS:{status}"]
    assert read.ATTEMPT_KEY not in row.state
    assert len([r for r in env.rows.values() if r.type == "todo_comment"]) == 1


def test_core_claim_close_and_unclaim(slices: Any) -> None:
    env = slices
    row = env.core.put("todo", tags=["STATUS:open"])
    run._claim_todo(env.store, row.id, "test")
    assert set(row.tags) == {"STATUS:doing", "claimed-by:lane-test"}
    run.unclaim_todo(env.store, row.id, "test")
    assert row.tags == ["STATUS:open"]
    run.close_todo(env.store, row.id, None, tags=("child-failed:11",))
    assert set(row.tags) == {"STATUS:done", "child-failed"}


def test_core_children_and_metadata_readers(slices: Any) -> None:
    env = slices
    parent = env.core.put("todo", data={"task_class": "document"})
    row = env.core.put(
        "todo", parent=parent.id, data={"generate": {"role": "reviewer"}}
    )
    env.core.put("todo", parent=parent.id).retired_at = env.now
    assert run._child_todo_count(env.store, parent.id) == 1
    assert run._is_generator(env.store, row.id)
    assert not run._mints_children(env.store, row.id)
    assert run._no_commit_kind(env.store, parent.id) == "task_class 'document'"
    assert run._no_commit_kind(env.store, row.id) == "generate role 'reviewer'"
    assert run._recorded_build_ref(env.store, row.id) is None
    assert run._skill_allow_only(env.store, row.id) is None
    newest = env.core.put("todo", parent=parent.id)
    row.state["core.updated_at"] = (env.now + timedelta(hours=1)).isoformat()
    assert [
        child.id for child in run._todo_children(env.store, parent.id, limit=1)
    ] == [row.id]
    assert newest.id != row.id


def test_core_rearm_reads_review_jobs_from_jobapi(
    slices: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = slices
    task = env.core.put(
        "todo", tags=["STATUS:done"], data={templates.PENDING_LAND_KEY: {"head": "new"}}
    )
    review = env.core.put(
        "todo",
        tags=["STATUS:done"],
        data={
            "generate": {"role": "reviewer", "from": f"td{task.id}"},
            templates.PRELAND_REVIEW_KEY: True,
        },
    )
    monkeypatch.setattr(jobapi, "on_run", lambda: True)
    jobs = Mock(return_value=[SimpleNamespace(id=12)])
    monkeypatch.setattr(jobapi, "runs", jobs)
    assert run.rearm_preland_review(env.store, task.id) == [review.id]
    assert templates.PENDING_LAND_KEY not in task.data
    assert review.data["rearmed_after_job"] == 12
    assert review.tags == ["STATUS:open"]


def test_core_submit_validator_is_ready_and_reads_core(slices: Any) -> None:
    env = slices
    row = env.core.put("todo", tags=["STATUS:open"])
    assert run.validate_submit(env.store, params={"todo_id": row.id}) is None
    assert "not found" in str(run._todo_rejection(env.store, 999))
    row.tags = ["STATUS:done"]
    assert "closed" in str(run._todo_rejection(env.store, row.id))
    spec = get_job_type("run_slice")
    assert spec is not None and spec.validate_submit_core_ready


def test_core_land_mint_uses_outcome_connection_and_refuses_old_jobs(
    slices: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = slices
    task = env.core.put("todo")
    ctx = SimpleNamespace(store=env.store, meta={})
    monkeypatch.setattr(run, "_land_head", lambda *a: "a" * 40)
    monkeypatch.setattr(run, "_land_params", lambda *a, **k: {"todo_id": task.id})
    monkeypatch.setattr(run, "_stamp_branch_files", lambda *a: None)
    monkeypatch.setattr(jobapi, "on_run", lambda: False)
    mint = Mock(return_value=(13, False))
    monkeypatch.setattr(_mint, "mint_job_once", mint)
    with pytest.raises(RuntimeError, match="core todos need job.run"):
        run._mint_land(ctx, task.id, Mock(), None)
    mint.assert_not_called()
    monkeypatch.setattr(jobapi, "on_run", lambda: True)
    assert run._mint_land(ctx, task.id, Mock(), None) == 13
    assert mint.call_args.kwargs["conn"] is env.connection


@pytest.mark.parametrize("interrupted", [None, False, True, "true", "True", 1])
def test_core_handback_reads_run_events(
    slices: Any, monkeypatch: pytest.MonkeyPatch, interrupted: Any
) -> None:
    env = slices
    task = env.core.put("todo")
    piece = env.core.put(
        "todo_comment", under=task.id, text="handoff: review: FIX\nchange"
    )
    monkeypatch.setattr(run, "_is_review_handback", lambda text: True)
    monkeypatch.setattr(jobapi, "on_run", lambda: True)
    monkeypatch.setattr(
        jobapi,
        "runs",
        lambda *a, **k: [
            SimpleNamespace(
                id=11,
                job_type="run_slice",
                executor="worker",
                params={},
                idem_key=None,
                origin="test",
                requires={},
                data={"interrupted_build": interrupted},
                finished_at=None,
            )
        ],
    )
    events: list[Any] = []
    monkeypatch.setattr(jobapi, "history", lambda *a, **k: events)
    assert run._pending_review_handback(env.store, task.id) == (piece.text, piece.pos)
    events.append(
        SimpleNamespace(
            at=env.now, payload={"text": f"run_slice: launched td{task.id} lane"}
        )
    )
    result = run._pending_review_handback(env.store, task.id)
    if interrupted is True or interrupted == "true":
        assert result == (piece.text, piece.pos)
    else:
        assert result is None


def test_core_fixes_grant_targets_use_each_kind_gate(slices: Any) -> None:
    env = slices
    task = env.core.put("todo")
    gripe = env.core.put("gripe")
    env.core.links.return_value = [SimpleNamespace(src=task.id, dst=gripe.id)]
    assert run._fixes_refs(env.store, task.id) == (f"td{task.id}", f"gr{gripe.id}")
    gripe.retired_at = env.now
    assert run._fixes_refs(env.store, task.id) == (f"td{task.id}",)


def test_core_job_projection_keeps_handles_leases_and_transition_clocks(
    slices: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = slices
    monkeypatch.setattr(jobapi, "on_run", lambda: True)
    row = SimpleNamespace(
        state="parked",
        job_type="run_slice",
        executor="worker",
        params={"todo_id": 1},
        idem_key=None,
        origin="test",
        requires={},
        data={},
        finished_at=None,
        queued_at=env.now - timedelta(days=1),
        claimed_at=env.now - timedelta(hours=1),
        served_until=env.now,
        lease_until=env.now + timedelta(hours=1),
        handle={"pid": 1},
        handle_open=True,
    )
    monkeypatch.setattr(jobapi, "get", lambda *a: row)
    monkeypatch.setattr(
        run,
        "_seconds_since",
        lambda stamp: -1 if stamp == row.lease_until.isoformat() else 0,
    )
    projected = run._job_row(env.store, 11)
    assert projected is not None
    status, meta = projected
    assert status == "parked" and meta["compute_handle"] == row.handle
    assert meta["lease_until"] == row.lease_until.isoformat()
    assert meta["_status_at"] == env.now.isoformat()
    assert not run._abandoned(meta)
    row.state = "cancel_requested"
    projected = run._job_row(env.store, 11)
    assert projected is not None and "_status_at" not in projected[1]
    monkeypatch.setattr(jobapi, "get", lambda *a: None)
    assert run._job_row(env.store, 11) == (run.ROW_ABSENT, {})


def test_core_gripe_grant_target_with_old_todo_links(
    slices: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = slices
    gripe = env.core.put("gripe")
    monkeypatch.setattr(read, "on_core", lambda kind: kind == "gripe")
    env.store.links_for.side_effect = None
    env.store.links_for.return_value = [SimpleNamespace(dst_ref_id=gripe.id)]
    assert run._fixes_refs(env.store, 10) == ("td10", f"gr{gripe.id}")
    env.store.get_ref.assert_not_called()


def test_native_land_refuses_other_repo_before_legacy_lease(
    slices: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.workers.job_types import land_slice as land

    env = slices
    task = env.core.put("todo", tags=["STATUS:open", "repo:sample"])
    monkeypatch.setattr(jobapi, "on_run", lambda: True)
    reason = land.validate_submit(
        env.store, params={"todo_id": task.id, "repo": "sample"}
    )
    assert (
        reason is not None and "per-repo job leases have no job.run contract" in reason
    )
    task.tags = ["STATUS:open"]
    assert land.validate_submit(env.store, params={"todo_id": task.id}) is None


def test_native_release_refuses_before_legacy_lease(
    slices: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.workers.job_types import repo_release as release

    env = slices
    task = env.core.put("todo", tags=["STATUS:open", "repo:sample"])
    params = {"todo_id": task.id, "repo": "sample"}
    monkeypatch.setattr(run, "factory_off", lambda: False)
    lease = "per-repo job lease has no job.run contract"
    monkeypatch.setattr(jobapi, "on_run", lambda: True)
    reason = release.validate_submit(env.store, params=params)
    assert reason is not None and lease in reason
    ctx = Mock(store=env.store, meta={"params": params})
    assert release.submit(ctx, None) is None
    ctx.record_failure.assert_called_once()
    assert lease in ctx.record_failure.call_args.args[0]
    monkeypatch.setattr(jobapi, "on_run", lambda: False)
    reason = release.validate_submit(env.store, params=params)
    assert reason is None or lease not in reason


def test_core_outcome_roundtrip_on_content(store: Store, content: Content) -> None:
    row = content.put(
        "todo", text="body", tags=["STATUS:doing", "claimed-by:lane-test"]
    )
    run._stamp_todo(store, row.id, {"dispatch": {"ready": True}, "pending_land": None})
    run._append_comment(store, row.id, "handoff: result", job_id=11)
    assert run.release_todo(store, row.id, "test") == 1
    found = read.one(content, row.id)
    assert found is not None
    assert found.state[read.ATTEMPT_KEY] == 1
    assert found.state[read.STATE_KEYS["dispatch"]] == {"ready": True}
    assert found.tags == ["STATUS:open"]
    assert "pending_land" not in read.meta(found)
    assert run._brief_parts(store, row.id)[:2] == ("body", "handoff: result")
    assert run._todo_chunks(store, row.id)[-1].meta[run.HANDOFF_JOB_KEY] == 11


def test_core_land_roundtrip_on_content(store: Store, content: Content) -> None:
    from precis.workers.job_types import land_slice as land

    task = content.put(
        "todo",
        tags=["STATUS:open"],
        data={templates.PENDING_LAND_KEY: {"head": "a" * 40}},
    )
    gripe = content.put("gripe", tags=["STATUS:open"])
    assert land.validate_submit(store, params={"todo_id": task.id}) is None
    land._record_land(store, task.id, "a" * 40, "repair")
    land._notify_gripe(store, gripe.id, "a" * 40, "repair", task.id)
    assert run._todo_status(store, task.id) == "done"
    assert land._landed_comment_sha(store, task.id) == "a" * 9
    found = read.one(content, gripe.id)
    assert found is not None and found.tags == ["STATUS:verify"]
    assert land._gripe_comments(store, gripe.id)[-1].startswith("resolved: " + "a" * 9)
