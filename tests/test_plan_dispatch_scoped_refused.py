"""A plan_dispatch job's ``roots`` param refuses, at the door and the worker.

A scoped pass is a different tick (the tick's store-wide steps over a partial
plan) and is not on the new layout yet (gr8889497). Until it is, the PRESENCE
of the key decides, any value: ``job/put`` refuses it, and a job already
queued with it runs no pass and ends refused, never a full pass (gr8889465).
The copied-door half is in ``tests/test_job_kind_core.py``, the job.run
worker half in ``tests/test_job_swap_2.py``, and the core-fixture half (the
worker over a live marked root, an ordinary pass unchanged) in
``tests/test_plan_markers_system_owned.py``; these need the plain store,
whose job rows the core fixture's open transaction blocks.
"""

from __future__ import annotations

import pytest

from precis.dispatch import Hub
from precis.store import Store
from precis.workers.job_types import plan_dispatch as tick

pytestmark = pytest.mark.db

SCOPED = "scoped plan passes are not on the new layout yet"


@pytest.mark.parametrize("roots", [[], [4]], ids=repr)
def test_a_queued_job_with_roots_ends_refused(
    store: Store, monkeypatch: pytest.MonkeyPatch, roots: list[int]
) -> None:
    """A job queued before the door refused it, run by the real executor."""
    from precis.store.types import Tag
    from precis.workers.executors import job_inproc

    passes: list[object] = []
    monkeypatch.setattr(tick, "run_pass", lambda *a, **k: passes.append(k))
    monkeypatch.setattr(job_inproc, "get_job_type", lambda name: tick.SPEC)
    ref = store.insert_ref(
        kind="job",
        slug=None,
        title="plan_dispatch scoped",
        meta={
            "executor": "job_inproc",
            "job_type": tick.NAME,
            "params": {"roots": roots},
        },
    )
    store.add_tag(ref.id, Tag.closed("STATUS", "queued"), set_by="agent")
    assert job_inproc.run_job_inproc_pass(store, limit=1)["claimed"] == 1
    assert passes == []
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT t.value, r.meta FROM refs r JOIN ref_tags rt USING (ref_id) "
            "JOIN tags t USING (tag_id) WHERE r.ref_id = %s "
            "AND t.namespace = 'STATUS'",
            (ref.id,),
        ).fetchone()
    assert row is not None
    status, meta = row
    assert status == "failed"
    assert meta["failure_class"] == "input"
    assert meta["error"] == SCOPED
    assert "plan_dispatch" not in meta


@pytest.mark.parametrize("roots", [[], None, [4]], ids=repr)
def test_the_job_door_refuses_a_roots_param(
    store: Store, hub: Hub, roots: object
) -> None:
    from precis.errors import BadInput
    from precis.handlers.job import JobHandler

    parent = store.insert_ref(kind="todo", slug=None, title="owner", meta={}).id
    with pytest.raises(BadInput) as err:
        JobHandler(hub=hub).put(
            job_type=tick.NAME, parent_id=parent, params={"roots": roots}
        )
    assert str(err.value).startswith(SCOPED), str(err.value)
    with store.pool.connection() as conn:
        row = conn.execute("SELECT count(*) FROM refs WHERE kind = 'job'").fetchone()
    assert row is not None and row[0] == 0


def test_the_old_job_door_queues_a_plan_dispatch_without_roots(
    store: Store, hub: Hub
) -> None:
    """The ordinary full pass still submits on the old layout (gr8889465)."""
    from precis.handlers.job import JobHandler

    parent = store.insert_ref(kind="todo", slug=None, title="owner", meta={}).id
    body = JobHandler(hub=hub).put(job_type=tick.NAME, parent_id=parent).body
    assert "STATUS:queued" in body, body
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT count(*) FROM refs WHERE kind = 'job' AND meta->>'job_type' = %s",
            (tick.NAME,),
        ).fetchone()
    assert row is not None and row[0] == 1
