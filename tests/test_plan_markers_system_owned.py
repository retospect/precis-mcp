"""Plan markers are system-owned on the todo kind (gr8889465).

The plan tick recognises a plan root by the ``plan-root`` tag
(``todocore.plan.is_root``, read by ``live_roots`` for the tick's
``_candidate_roots`` and by ``ancestor_markers``); plan membership is the
todo tree under that root (``todocore.plan.subtree``). The old membership tag
``plan:<root>`` was cut by the copy and core never reads it. An ordinary
caller of the todo doors, the owner included, may neither add nor remove
either marker: through tag, or through put's tags. The system writer and the
factory's own raw Content writes keep them. Each refusal is checked door to
worker: the tick's loader sees no change.

Fixture: the core DB of ``tests/test_core_gate_pipeline.py``.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp_dispatch_pg.registry import link_type_put

from precis.testing.content import registry_rows
from precis.todocore import plan as todocore_plan
from precis.todocore.links import BLOCKED_BY
from precis.workers.job_types import plan_dispatch as tick
from tests.test_core_gate_pipeline import _call, _records
from tests.test_core_gate_pipeline import core as core

pytestmark = pytest.mark.db

ROOT = todocore_plan.ROOT_TAG


@pytest.fixture(autouse=True)
def _no_job_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loader's job half reads the old job tables the fixture renames away;
    these trees have no runs, so its todo half is the whole answer."""
    monkeypatch.setattr(tick.jobapi, "runs", lambda *args, **kwargs: [])


@pytest.fixture(autouse=True)
def _blocker_links(core: SimpleNamespace) -> None:
    """The loader reads blocker edges; register the relation it asks for."""
    if BLOCKED_BY not in registry_rows(core.db, links=True):
        link_type_put(core.db, slug=BLOCKED_BY)


@pytest.fixture(params=["fleet-builder", "cli"])
def caller(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """A worker source and an owner source: neither is exempt."""
    monkeypatch.setenv("PRECIS_SOURCE", request.param)
    return str(request.param)


def _plans(core: SimpleNamespace) -> dict[int, int | None]:
    """What the tick loads: node id -> its plan root."""
    loaded = tick._load_core(SimpleNamespace(pool=core.pool), None)
    return {id: node.root for id, node in loaded.nodes.items()}


def _refused(body: str, failed: bool, name: str) -> None:
    assert failed, body
    assert f"{name} is system-owned" in body, body


def test_an_ordinary_caller_cannot_make_a_tree_a_plan(
    core: SimpleNamespace, caller: str
) -> None:
    tree = core.content.put("todo", title="Tree", text="t", tags=["STATUS:open"])
    leaf = core.content.put(
        "todo", title="Leaf", text="l", parent=tree.id, tags=["STATUS:open"]
    )
    assert _plans(core) == {}
    body, failed = _call(core, "tag", {"kind": "todo", "id": tree.id, "add": [ROOT]})
    _refused(body, failed, ROOT)
    assert ROOT not in core.content.get(tree.id)[0].tags
    assert _plans(core) == {}
    assert leaf.id not in _plans(core)


def test_an_ordinary_caller_cannot_put_a_todo_into_a_plan_by_tag(
    core: SimpleNamespace, caller: str
) -> None:
    root = core.content.put("todo", title="Plan", text="p", tags=["STATUS:open", ROOT])
    loose = core.content.put("todo", title="Loose", text="l", tags=["STATUS:open"])
    before = _plans(core)
    assert before == {root.id: root.id}
    for name in (ROOT, f"plan:{root.id}"):
        body, failed = _call(
            core, "tag", {"kind": "todo", "id": loose.id, "add": [name]}
        )
        _refused(body, failed, name)
    assert core.content.get(loose.id)[0].tags == ["STATUS:open"]
    assert _plans(core) == before


def test_an_ordinary_caller_cannot_take_a_marker_off_a_plan(
    core: SimpleNamespace, caller: str
) -> None:
    root = core.content.put("todo", title="Plan", text="p", tags=["STATUS:open", ROOT])
    child = core.content.put(
        "todo", title="Step", text="s", parent=root.id, tags=["STATUS:open"]
    )
    before = _plans(core)
    assert before == {root.id: root.id, child.id: root.id}
    body, failed = _call(core, "tag", {"kind": "todo", "id": root.id, "remove": [ROOT]})
    _refused(body, failed, ROOT)
    assert ROOT in core.content.get(root.id)[0].tags
    assert _plans(core) == before


def test_put_with_a_plan_marker_is_refused_at_creation(
    core: SimpleNamespace, caller: str
) -> None:
    root = core.content.put("todo", title="Plan", text="p", tags=["STATUS:open", ROOT])
    before = _plans(core)
    for name in (ROOT, f"plan:{root.id}"):
        body, failed = _call(
            core, "put", {"kind": "todo", "text": "mine now", "tags": [name]}
        )
        _refused(body, failed, name)
    assert [r.id for r in _records(core, "todo")] == [root.id]
    assert _plans(core) == before


#: The plan markers the tick reads from a todo's data, each with a value that
#: marks (plans.nodes.node_kind): gate, loop, generator and phase nodes root a
#: plan candidate (plan_dispatch._candidate_roots); op makes a node a task the
#: tick mints a run for.
DATA_MARKERS = {
    "gate": {"after": []},
    "loop": {"body": "td1"},
    "generate": {"role": "reviewer"},
    "auto_close": True,
    "op": "run_slice",
}


@pytest.mark.parametrize("key", sorted(DATA_MARKERS))
@pytest.mark.parametrize("argument", ["meta", "data"])
def test_put_refuses_a_plan_data_marker(
    core: SimpleNamespace, caller: str, key: str, argument: str
) -> None:
    body, failed = _call(
        core, "put", {"kind": "todo", "text": "x", argument: {key: DATA_MARKERS[key]}}
    )
    assert failed and f"data key {key!r} not available" in body, body
    assert _records(core, "todo") == []
    assert _plans(core) == {}


@pytest.mark.parametrize("key", sorted(DATA_MARKERS))
@pytest.mark.parametrize("argument", ["meta", "data"])
def test_edit_refuses_to_set_a_plan_data_marker(
    core: SimpleNamespace, caller: str, key: str, argument: str
) -> None:
    tree = core.content.put("todo", title="Tree", text="t", tags=["STATUS:open"])
    body, failed = _call(
        core,
        "edit",
        {"kind": "todo", "id": tree.id, argument: {key: DATA_MARKERS[key]}},
    )
    assert failed and f"data key {key!r} not available" in body, body
    assert key not in (core.content.get(tree.id)[0].data or {})
    assert _plans(core) == {}


@pytest.mark.parametrize("key", sorted(DATA_MARKERS))
@pytest.mark.parametrize("argument", ["meta", "data"])
def test_edit_refuses_to_clear_a_plan_data_marker(
    core: SimpleNamespace, caller: str, key: str, argument: str
) -> None:
    door = core.handlers["todo"]
    node_id = door.put_system(
        "node", tags=["STATUS:open"], meta={key: DATA_MARKERS[key]}
    )
    before = core.content.get(node_id)[0].data
    plans = _plans(core)
    # A gate, loop, generator or phase node is itself a plan candidate.
    assert (node_id in plans) is (key != "op")
    body, failed = _call(
        core, "edit", {"kind": "todo", "id": node_id, argument: {key: None}}
    )
    assert failed and f"data key {key!r} not available" in body, body
    assert core.content.get(node_id)[0].data == before
    assert _plans(core) == plans


def test_the_system_principal_still_marks_and_unmarks_a_plan(
    core: SimpleNamespace,
) -> None:
    door = core.handlers["todo"]
    root_id = door.put_system("plan", tags=["STATUS:open", ROOT])
    child = core.content.put(
        "todo", title="Step", text="s", parent=root_id, tags=["STATUS:open"]
    )
    assert _plans(core) == {root_id: root_id, child.id: root_id}
    # The factory writes markers on raw Content (plans.templates, land_slice).
    other = core.content.put("todo", title="Other", text="o", tags=["STATUS:open"])
    core.content.tag(other.id, add=[ROOT])
    core.content.tag(root_id, remove=[ROOT])
    assert _plans(core) == {other.id: other.id}


def test_the_todo_kind_declares_its_plan_markers() -> None:
    from precis.content.kinds.todo import TodoHandler

    assert ROOT in TodoHandler.system_tags
    assert "plan:" in TodoHandler.system_tags


# ── a job's roots param refuses: no scoped pass on the new layout ──────────

SCOPED = "scoped plan passes are not on the new layout yet"


def _job(
    monkeypatch: pytest.MonkeyPatch, store: object, params: dict[str, object]
) -> tuple[Mock, list[dict[str, object]]]:
    """Run ``_dispatch`` for a plan_dispatch job whose stored params are
    ``params`` (``job/put`` stores them verbatim, so a queued job reaches the
    worker with exactly this). Returns the ctx and every ``run_pass`` call."""
    passes: list[dict[str, object]] = []

    def run_pass(store: object, **kwargs: object) -> tick.PassResult:
        passes.append(kwargs)
        return tick.PassResult(dry_run=True)

    monkeypatch.setattr(tick, "run_pass", run_pass)
    monkeypatch.setattr(tick, "read_only_reason", lambda store, params: None)
    ctx = Mock()
    ctx.store = store
    ctx.meta = {"params": params}
    tick._dispatch(ctx, tick.SPEC)
    return ctx, passes


def _refused_job(ctx: Mock, passes: list[dict[str, object]]) -> None:
    assert passes == []
    ctx.record_failure.assert_called_once_with(SCOPED, failure_class="input")
    ctx.set_meta.assert_not_called()


@pytest.mark.parametrize("roots", [[], None, "4", 0, {}, [[4]]], ids=repr)
def test_a_roots_param_of_any_value_dispatches_nothing(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, roots: object
) -> None:
    """The key's presence decides, not its truth value: an empty list never
    becomes a full pass."""
    _refused_job(*_job(monkeypatch, SimpleNamespace(pool=core.pool), {"roots": roots}))


def test_a_marked_live_root_in_roots_dispatches_nothing(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = core.content.put("todo", title="Plan", text="p", tags=["STATUS:open", ROOT])
    leaf = core.content.put(
        "todo", title="Leaf", text="l", parent=root.id, tags=["STATUS:open"]
    )
    assert _plans(core) == {root.id: root.id, leaf.id: root.id}
    store = SimpleNamespace(pool=core.pool)
    _refused_job(*_job(monkeypatch, store, {"roots": [root.id]}))
    _refused_job(*_job(monkeypatch, store, {"roots": [root.id], "dry_run": True}))


@pytest.mark.parametrize("params", [{}, {"dry_run": True}, {"dry_run": False}])
def test_a_pass_without_the_key_is_unchanged(
    core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, params: dict[str, object]
) -> None:
    ctx, passes = _job(monkeypatch, SimpleNamespace(pool=core.pool), params)
    assert len(passes) == 1 and passes[0].get("roots") is None
    assert passes[0]["dry_run"] is False
    ctx.record_failure.assert_not_called()
    ctx.set_meta.assert_called_once()


def test_check_sample_loads_a_metadata_only_root_as_before(
    core: SimpleNamespace,
) -> None:
    """The loader keeps its contract for trusted callers: ``todocore.check``
    hands it discovery's own candidates, an ``auto_close`` phase without the
    ``plan-root`` tag among them, and compares the tree the tick loads."""
    from precis.todocore import check

    door = core.handlers["todo"]
    phase = door.put_system("phase", tags=["STATUS:open"], meta={"auto_close": True})
    step = core.content.put(
        "todo", title="Step", text="s", parent=phase, tags=["STATUS:open"]
    )
    store = SimpleNamespace(pool=core.pool)
    with core.pool.connection() as conn:
        assert phase in tick._candidate_roots(conn, content=core.content)
    loaded = tick._load(store, [phase])
    assert {id: n.root for id, n in loaded.nodes.items()} == {
        phase: phase,
        step.id: phase,
    }
    new = check._load_new(
        core.content,
        {"roots": [phase], "old_candidates": [], "core_candidates": [phase]},
    )
    seen = {id for group in new.values() for id in group["nodes"]}
    assert {phase, step.id} <= seen


def test_an_ordinary_caller_cannot_tag_a_todo_release_pass(
    core: SimpleNamespace, caller: str
) -> None:
    """``release-pass`` marks the release plan ``_open_release_pass`` trusts
    (the oldest open one); only ``plans.templates.mint_release_pass`` writes
    it, on raw Content. The template door (put mode=plan) is legacy-only."""
    from precis.content.kinds.todo import TodoHandler

    assert "release-pass" in TodoHandler.system_tags
    todo = core.content.put("todo", title="Old", text="o", tags=["STATUS:open"])
    for args in ({"add": ["release-pass"]}, {"remove": ["release-pass"]}):
        body, failed = _call(core, "tag", {"kind": "todo", "id": todo.id, **args})
        _refused(body, failed, "release-pass")
    body, failed = _call(
        core, "put", {"kind": "todo", "text": "x", "tags": ["release-pass"]}
    )
    _refused(body, failed, "release-pass")
    assert "release-pass" not in core.content.get(todo.id)[0].tags
    assert [r.id for r in _records(core, "todo")] == [todo.id]


def test_an_ordinary_caller_cannot_tag_a_todo_moot(
    core: SimpleNamespace, caller: str
) -> None:
    """``verdict:moot`` makes the tick close a plan; only the tick and the run
    worker write it (plan_dispatch._step_moot, run_slice.close_todo)."""
    from precis.plans.nodes import MOOT_TAG

    assert MOOT_TAG == "verdict:moot"
    root = core.content.put("todo", title="Plan", text="p", tags=["STATUS:open", ROOT])
    for args in ({"add": [MOOT_TAG]}, {"remove": [MOOT_TAG]}):
        body, failed = _call(core, "tag", {"kind": "todo", "id": root.id, **args})
        _refused(body, failed, MOOT_TAG)
    body, failed = _call(core, "put", {"kind": "todo", "text": "x", "tags": [MOOT_TAG]})
    _refused(body, failed, MOOT_TAG)
    assert MOOT_TAG not in core.content.get(root.id)[0].tags
