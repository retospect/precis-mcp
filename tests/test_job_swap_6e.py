"""CAD and structure products outlive their successful producing runs."""

from __future__ import annotations

import ast
import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import numpy as np
import psycopg
import pytest
from mcp_dispatch_pg import Content, Record

from precis import alerts, jobapi, jobrun, liveness
from precis.cad import products as cad_products
from precis.cad.scene import parse_source
from precis.content import bind
from precis.store import Store
from precis.structure import Cell, Scene
from precis.testing import jobrun as fixtures
from precis.testing.content import migration_bytes, register_type, registry_rows
from precis.workers.executors import claude_inproc
from precis.workers.executors._context import DispatchContext
from precis.workers.job_types import cad_discuss, cad_propose, structure_propose

job_run_enabled = fixtures.job_run_enabled
job_store_connection = fixtures.job_store_connection
HOLDER = jobrun.Holder("test-worker", "worker", "first")
SOURCE = "component plate\nbody add cyl:r10mmh2mm"
OPS: list[dict[str, Any]] = [
    {"op": "add_atom", "element": "O", "frac": [0.5, 0.5, 0.5]}
]
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def parents(job_store_connection: psycopg.Connection[Any]) -> dict[str, list[int]]:
    conn = job_store_connection
    rows = registry_rows(conn)
    for kind, code in (("cad", "ca"), ("structure", "st")):
        if kind not in rows:
            register_type(conn, type=kind, code=code)
    content = bind(conn, actor=jobapi.WORKER_ACTOR)
    result = {
        kind: [content.put(kind, title=f"Design {i}").id for i in range(2)]
        for kind in ("cad", "structure")
    }
    conn.commit()
    return result


@pytest.fixture
def worker_setup(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        liveness, "worker_identity", lambda: (HOLDER.boot, HOLDER.process, HOLDER.host)
    )
    monkeypatch.setattr(alerts, "raise_alert", Mock())
    monkeypatch.setattr(alerts, "resolve_alert_by_fingerprint", Mock())
    monkeypatch.setattr(claude_inproc.job_footprint, "take", lambda _: {})
    monkeypatch.setattr(store, "cad_load", lambda _: (parse_source(SOURCE), {}))
    monkeypatch.setattr(store, "field_loader", lambda: None)
    scene = Scene(cell=Cell(np.eye(3) * 10, (False, False, False)))
    monkeypatch.setattr(store, "structure_load", lambda _: (scene, {}))


def _context(
    store: Store,
    conn: psycopg.Connection[Any],
    job_type: str,
    parent: int,
    params: dict[str, Any],
) -> DispatchContext:
    number, created = jobrun.put(
        conn,
        job_type,
        "claude_inproc",
        jobapi.WORKER_ACTOR,
        params=params,
        parent=parent,
        thing=True,
        title="Design request",
    )
    assert created
    run = jobrun.take(conn, number, HOLDER, timedelta(minutes=5))
    assert run is not None and run.record is not None and run.record != parent
    conn.commit()
    return claude_inproc._build_dispatch_context(
        store, number, "Design request", jobapi.run_meta(run)
    )


def _records(content: Content, kind: str, parent: int) -> list[Record]:
    rows = content.find(types=kind, under=parent, order="created", limit=1000)
    assert isinstance(rows, list)
    return rows


@pytest.mark.parametrize(
    "job_type", ["cad_propose", "cad_discuss", "structure_propose"]
)
@pytest.mark.parametrize("outcome", ["succeeded", "failed", "model-error"])
@pytest.mark.usefixtures("job_run_enabled", "worker_setup")
@pytest.mark.db
def test_writer_saves_only_on_success(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parents: dict[str, list[int]],
    monkeypatch: pytest.MonkeyPatch,
    job_type: str,
    outcome: str,
) -> None:
    conn = job_store_connection
    cases: dict[str, tuple[Any, str, str, str, dict[str, Any]]] = {
        "cad_propose": (
            cad_propose,
            "cad_proposal",
            "cad",
            json.dumps({"source": SOURCE, "rationale": "A solid plate"}),
            {
                "source": SOURCE,
                "rationale": "A solid plate",
                "valid": True,
                "warnings": [],
            },
        ),
        "cad_discuss": (
            cad_discuss,
            "cad_turn",
            "cad",
            "The plate is one connected body.",
            {"answer": "The plate is one connected body."},
        ),
        "structure_propose": (
            structure_propose,
            "structure_proposal",
            "structure",
            json.dumps({"ops": OPS, "rationale": "Add oxygen"}),
            {"ops": OPS, "rationale": "Add oxygen", "valid": True},
        ),
    }
    module, kind, parent_kind, reply, expected = cases[job_type]
    parent = parents[parent_kind][0]
    params = {f"{parent_kind}_ref_id": parent, "instruction": "Describe or improve it"}
    real_ctx = _context(store, conn, job_type, parent, params)
    # Hold the dispatch's finish until its queued result has been inspected.
    finish = Mock()
    append = Mock(wraps=real_ctx.append_chunk)
    ctx = replace(real_ctx, set_status=finish, append_chunk=append)
    model = Mock(return_value=SimpleNamespace(text=reply, error=None))
    if outcome == "model-error":
        model.side_effect = RuntimeError("Model unavailable")
    monkeypatch.setattr(module, "route", model)
    assert module.SPEC.dispatch is not None
    module.SPEC.dispatch(ctx, module.SPEC)
    model.assert_called_once()
    content = bind(conn, actor=jobapi.WORKER_ACTOR)
    assert _records(content, kind, parent) == []
    assert all(call.args[0] != "job_result" for call in append.call_args_list)
    if outcome == "model-error":
        assert ctx.pending_results == []
        run = jobrun.get(conn, ctx.ref_id)
        assert run is not None and run.state == "failed"
        return

    expected.update(params)
    expected["run"] = ctx.ref_id
    [queued] = ctx.pending_results
    assert queued["under"] == parent and queued["data"] == expected
    assert json.loads(queued["text"]) == {
        k: v for k, v in expected.items() if k != "run"
    }
    finish.assert_called_once_with("succeeded")
    real_ctx.set_status(outcome)
    records = _records(content, kind, parent)
    if outcome == "failed":
        assert records == []
        return
    [record] = records
    assert record.type == kind and record.root == parent and record.parent is None
    assert record.data == expected and record.title == "Design request"
    assert _records(content, kind, parents[parent_kind][1]) == []
    conn.commit()
    assert (
        jobrun.sweep(
            conn, datetime.now(UTC) + timedelta(seconds=1), jobapi.WORKER_ACTOR
        )
        == 1
    )
    assert _records(content, kind, parent)[0].id == record.id


@pytest.mark.db
@pytest.mark.usefixtures("job_run_enabled")
def test_cad_page_readers_scope_order_and_record_links(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parents: dict[str, list[int]],
) -> None:
    from precis_web.routes import cad

    conn = job_store_connection
    content = bind(conn, actor=jobapi.WORKER_ACTOR)
    parent, other = parents["cad"]
    assert cad._recent_proposals(store, parent) == []
    proposals = [
        content.put(
            "cad_proposal",
            under=parent,
            data={"source": f"source {i}", "instruction": str(i)},
        )
        for i in range(8)
    ]
    turns = [
        content.put(
            "cad_turn", under=parent, data={"instruction": f"Q{i}", "answer": f"A{i}"}
        )
        for i in range(42)
    ]
    outsider = content.put("cad_proposal", under=other, data={"source": "other"})
    content.put(
        "cad_turn", under=other, data={"instruction": "other", "answer": "other"}
    )
    conn.commit()
    recent = cad._recent_proposals(store, parent)
    assert [row["job_id"] for row in recent] == [r.id for r in reversed(proposals[-6:])]
    assert [row["proposal"]["source"] for row in recent] == [
        f"source {i}" for i in range(7, 1, -1)
    ]
    assert all(row["status"] == "succeeded" and row["created"] for row in recent)
    selected = cad._proposal_by_job(store, parent, proposals[0].id)
    assert selected is not None and selected["proposal"]["source"] == "source 0"
    assert cad._proposal_by_job(store, parent, outsider.id) is None
    assert cad._proposal_by_job(store, parent, turns[0].id) is None
    assert cad._proposal_by_job(store, parent, 9_000_000_000) is None
    thread = cad._discussion_thread(store, parent)
    assert [row["job_id"] for row in thread] == [r.id for r in turns[-40:]]
    assert [row["answer"] for row in thread] == [f"A{i}" for i in range(2, 42)]
    assert cad._latest_proposal(store, parent) == recent[0]
    content.retire(proposals[0].id, replaced_by=proposals[-1].id)
    conn.commit()
    assert cad._proposal_by_job(store, parent, proposals[0].id) is None


@pytest.mark.db
@pytest.mark.usefixtures("job_run_enabled")
@pytest.mark.parametrize(
    "endpoint", ["cad_instruct", "cad_discuss", "structure_instruct"]
)
def test_submission_places_run_under_design(
    store: Store,
    parents: dict[str, list[int]],
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
) -> None:
    from precis_web.routes import cad, structure

    module = structure if endpoint == "structure_instruct" else cad
    kind = "structure" if module is structure else "cad"
    parent = parents[kind][0]
    monkeypatch.setattr(module, "get_store", lambda _: store)
    resolver = "resolve_live_slug_ref" if module is structure else "_require_ref"
    monkeypatch.setattr(module, resolver, lambda *a, **k: SimpleNamespace(id=parent))
    dispatch = AsyncMock(return_value=("Created", None))
    monkeypatch.setattr(module, "await_dispatch", dispatch)
    response = asyncio.run(
        getattr(module, endpoint)(SimpleNamespace(), "design", " Change it ")
    )
    assert response.status_code == 303
    dispatch.assert_awaited_once()
    payload = dispatch.call_args.args[2]
    assert payload["kind"] == "job" and payload["parent_id"] == parent
    assert payload["params"] == {
        f"{kind}_ref_id": parent,
        "slug": "design",
        "instruction": "Change it",
    }


@pytest.mark.db
@pytest.mark.usefixtures("job_run_enabled")
@pytest.mark.parametrize("endpoint", ["cad_apply", "cad_apply_in_place"])
def test_apply_uses_selected_record_id(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parents: dict[str, list[int]],
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
) -> None:
    from precis_web.routes import cad

    content = bind(job_store_connection, actor=jobapi.WORKER_ACTOR)
    parent = parents["cad"][0]
    selected = content.put(
        "cad_proposal", under=parent, data={"source": SOURCE, "valid": True}
    )
    content.put(
        "cad_proposal", under=parent, data={"source": "newer source", "valid": True}
    )
    job_store_connection.commit()
    handler = Mock()
    monkeypatch.setattr(cad, "get_store", lambda _: store)
    monkeypatch.setattr(cad, "_require_ref", lambda *a: SimpleNamespace(id=parent))
    monkeypatch.setattr(
        cad,
        "get_runtime",
        lambda _: SimpleNamespace(hub=SimpleNamespace(handler_for=lambda _: handler)),
    )
    kwargs: dict[str, Any] = {"job_id": selected.id}
    if endpoint == "cad_apply":
        kwargs.update(to="derived", delete_original="")
    response = asyncio.run(
        getattr(cad, endpoint)(SimpleNamespace(), "design", **kwargs)
    )
    assert response.status_code == 303
    if endpoint == "cad_apply":
        handler.derive.assert_called_once_with(id="design", to="derived", text=SOURCE)
    else:
        handler.put.assert_called_once_with(id="design", text=SOURCE)


@pytest.mark.db
@pytest.mark.usefixtures("job_run_enabled", "worker_setup")
def test_discussion_prompt_reads_only_prior_turns_of_its_part(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parents: dict[str, list[int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    parent, other = parents["cad"]
    content = bind(conn, actor=jobapi.WORKER_ACTOR)
    assert cad_products.prior_turns(content, parent, 0) == []
    ctx = _context(
        store,
        conn,
        "cad_discuss",
        parent,
        {"cad_ref_id": parent, "instruction": "Next"},
    )
    content.put(
        "cad_turn",
        under=parent,
        data={"run": ctx.ref_id, "instruction": "Self", "answer": "Self"},
    )
    for i in range(4):
        content.put(
            "cad_turn", under=parent, data={"instruction": f"Q{i}", "answer": f"A{i}"}
        )
    content.put(
        "cad_turn", under=other, data={"instruction": "Other", "answer": "Other"}
    )
    conn.commit()
    expected = [{"instruction": f"Q{i}", "answer": f"A{i}"} for i in range(4)]
    assert (
        cad_products.prior_turns(content, parent, ctx.ref_id, limit=2) == expected[:2]
    )
    assert cad_products.prior_turns(content, parent, ctx.ref_id) == expected
    model = Mock(return_value=SimpleNamespace(text="Answer", error=None))
    monkeypatch.setattr(cad_discuss, "route", model)
    cad_discuss._dispatch(ctx, cad_discuss.SPEC)
    prompt = model.call_args.args[0].prompt
    assert prompt.index("Q: Q0") < prompt.index("Q: Q1") < prompt.index("Q: Q3")
    assert "Q: Other" not in prompt and "Q: Self" not in prompt


@pytest.mark.db
@pytest.mark.usefixtures("job_run_enabled")
def test_prior_turns_paginate_without_truncating_history(
    job_store_connection: psycopg.Connection[Any], parents: dict[str, list[int]]
) -> None:
    content = bind(job_store_connection, actor=jobapi.WORKER_ACTOR)
    parent = parents["cad"][0]
    for i in range(1001):
        content.put(
            "cad_turn", under=parent, data={"instruction": f"Q{i}", "answer": f"A{i}"}
        )
    turns = cad_products.prior_turns(content, parent, 0)
    assert len(turns) == 1001
    assert turns[0]["answer"] == "A0" and turns[-1]["answer"] == "A1000"


@pytest.mark.db
@pytest.mark.usefixtures("job_run_enabled")
def test_structure_page_reads_latest_of_its_structure(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parents: dict[str, list[int]],
) -> None:
    from precis_web.routes import structure

    content = bind(job_store_connection, actor=jobapi.WORKER_ACTOR)
    parent, other = parents["structure"]
    assert structure._latest_proposal(store, parent) is None
    content.put(
        "structure_proposal", under=parent, data={"ops": [], "rationale": "Old"}
    )
    latest_data: dict[str, Any] = {"ops": OPS, "rationale": "New"}
    latest = content.put("structure_proposal", under=parent, data=latest_data)
    content.put(
        "structure_proposal", under=other, data={"ops": [], "rationale": "Other"}
    )
    job_store_connection.commit()
    proposal = structure._latest_proposal(store, parent)
    assert proposal is not None
    assert proposal["job_id"] == latest.id and proposal["proposal"] == latest.data
    assert proposal["status"] == "succeeded" and proposal["created"]


def _request_run(
    conn: psycopg.Connection[Any],
    job_type: str,
    parent: int,
    instruction: str,
    created: datetime,
    state: str = "queued",
) -> int:
    number, _ = jobrun.put(
        conn,
        job_type,
        "claude_inproc",
        jobapi.WORKER_ACTOR,
        params={"instruction": instruction},
        parent=parent,
        thing=True,
        title="Design request",
    )
    values: dict[str, Any] = {"created_at": created, "queued_at": created}
    if state != "queued":
        values.update(state=state, finished_at=created)
    fixtures.seed_run_fields(conn, number, **values)
    return number


@pytest.mark.db
@pytest.mark.usefixtures("job_run_enabled")
def test_cad_pages_list_unfinished_requests_with_their_state(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parents: dict[str, list[int]],
) -> None:
    from precis_web.routes import cad

    conn = job_store_connection
    content = bind(conn, actor=jobapi.WORKER_ACTOR)
    parent, other = parents["cad"]
    saved = content.put("cad_proposal", under=parent, data={"source": "saved"})
    answered = content.put(
        "cad_turn", under=parent, data={"instruction": "Q", "answer": "A"}
    )
    conn.commit()
    later = datetime.now(UTC) + timedelta(minutes=1)
    queued = _request_run(conn, "cad_propose", parent, "queued one", later)
    failed = _request_run(
        conn,
        "cad_propose",
        parent,
        "failed one",
        later + timedelta(minutes=1),
        "failed",
    )
    _request_run(
        conn, "cad_propose", parent, "done", later + timedelta(minutes=2), "succeeded"
    )
    _request_run(conn, "cad_propose", other, "elsewhere", later)
    asking = _request_run(conn, "cad_discuss", parent, "Still thinking?", later)
    conn.commit()

    recent = cad._recent_proposals(store, parent)
    assert [(r["job_id"], r["status"]) for r in recent] == [
        (failed, "failed"),
        (queued, "queued"),
        (saved.id, "succeeded"),
    ]
    assert recent[1]["instruction"] == "queued one" and recent[1]["proposal"] is None
    assert [r["job_id"] for r in cad._recent_proposals(store, parent, limit=2)] == [
        failed,
        queued,
    ]
    thread = cad._discussion_thread(store, parent)
    assert [(t["job_id"], t["status"], t["answer"]) for t in thread] == [
        (answered.id, "succeeded", "A"),
        (asking, "queued", ""),
    ]
    assert thread[1]["instruction"] == "Still thinking?"


@pytest.mark.db
@pytest.mark.usefixtures("job_run_enabled")
def test_structure_page_shows_a_newer_unfinished_request(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parents: dict[str, list[int]],
) -> None:
    from precis_web.routes import structure

    conn = job_store_connection
    content = bind(conn, actor=jobapi.WORKER_ACTOR)
    parent, other = parents["structure"]
    now = datetime.now(UTC)
    _request_run(conn, "structure_propose", parent, "old", now - timedelta(days=1))
    conn.commit()
    pending = structure._latest_proposal(store, parent)
    assert pending is not None and pending["status"] == "queued"
    data: dict[str, Any] = {"ops": OPS}
    saved = content.put("structure_proposal", under=parent, data=data)
    conn.commit()
    proposal = structure._latest_proposal(store, parent)
    assert proposal is not None and proposal["job_id"] == saved.id
    newer = _request_run(
        conn, "structure_propose", parent, "new", now + timedelta(minutes=1), "failed"
    )
    _request_run(conn, "structure_propose", other, "other", now + timedelta(minutes=2))
    conn.commit()
    proposal = structure._latest_proposal(store, parent)
    assert proposal is not None
    assert (proposal["job_id"], proposal["status"]) == (newer, "failed")
    assert proposal["proposal"] is None


@pytest.mark.db
@pytest.mark.usefixtures("job_run_enabled")
def test_product_migration_is_idempotent_with_parent_rules(
    job_store_connection: psycopg.Connection[Any],
) -> None:
    conn = job_store_connection
    source = next(
        data
        for name, data in migration_bytes()
        if name.endswith("/0004_job_products.sql")
    )
    before = registry_rows(conn)
    for _ in range(2):
        conn.execute(source.decode("utf-8"))
    after = registry_rows(conn)
    for kind, code, module, parent in (
        ("cad_proposal", "cq", "cad", "cad"),
        ("cad_turn", "cu", "cad", "cad"),
        ("structure_proposal", "sq", "structure", "structure"),
    ):
        row = after[kind]
        assert row == before[kind]
        assert (row["code"], row["module"], row["parents"]) == (code, module, [parent])
        assert row["history"] is False and row["purge"] is False and row["derive"] == []


def test_only_product_modules_name_product_type_slugs() -> None:
    slugs = {"cad_proposal", "cad_turn", "structure_proposal"}
    owners = set()
    for path in (ROOT / "src").rglob("*.py"):
        if any(
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value in slugs
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        ):
            owners.add(path.relative_to(ROOT).as_posix())
    assert owners == {"src/precis/cad/products.py", "src/precis/structure/products.py"}
