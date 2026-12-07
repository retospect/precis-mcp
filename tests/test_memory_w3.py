"""Optional workers and maintenance respect memory's selected content layout."""

from __future__ import annotations

import argparse
import logging
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content

import precis.content as api
from precis import jobapi
from precis.cli import conventions, maintenance, mention_backfill
from precis.store import Store
from precis.workers import axis_pass, gripe_triage, inbound_ground_backfill
from tests.workers._helpers import make_mock_bge_m3, seed_chunk, seed_ref
from tests.workers.test_gripe_triage import (
    _comments,
    _gripe,
    _light,
    _llm,
    _open_tag_values,
    _verdict,
)
from tests.workers.test_gripe_triage_memory import _run
from tests.workers.test_inbound_ground import _seed_hub, _seed_memory_claim


@pytest.fixture
def core_store(
    store: Store,
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> Store:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    monkeypatch.setattr(
        store,
        "pool",
        SimpleNamespace(connection=lambda: nullcontext(content_db), close=lambda: None),
    )
    monkeypatch.setattr(api, "bind", Mock(return_value=content))
    return store


@pytest.mark.db
@pytest.mark.parametrize("core", [False, True])
def test_axis_claim_keeps_other_kinds(
    store: Store, monkeypatch: pytest.MonkeyPatch, core: bool
) -> None:
    memory = seed_ref(store, kind="memory", title="Memory to classify")
    paper = seed_ref(store, kind="paper", title="Paper to classify")
    for ref_id in (memory, paper):
        seed_chunk(store, ref_id=ref_id, text="Classification context")
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory" if core else "")

    with store.pool.connection() as conn:
        rows = axis_pass._claim_ref(
            conn,
            "domain",
            {"applies_to_kinds": ["memory", "paper"]},
            version="1",
            limit=10,
            ref_ids=[memory, paper],
        )

    assert {row["ref_id"] for row in rows} == ({paper} if core else {memory, paper})


def test_memory_only_axis_claim_runs_no_query(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    conn = Mock()
    with caplog.at_level(logging.INFO, logger=axis_pass.__name__):
        assert (
            axis_pass._claim_ref(
                conn,
                "domain",
                {"applies_to_kinds": ["memory"]},
                version="1",
                limit=10,
                ref_ids=None,
            )
            == []
        )

    conn.execute.assert_not_called()
    assert [record.getMessage() for record in caplog.records] == [
        "axis domain has nothing to claim while memory is on the new layout"
    ]


@pytest.mark.db
@pytest.mark.parametrize("core", [False, True])
def test_backfill_claim_and_refresh_use_current_layout(
    store: Store, monkeypatch: pytest.MonkeyPatch, core: bool
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    memory = _seed_memory_claim(store)
    finding = _seed_hub(store)
    embedder = make_mock_bge_m3()
    # Existing memory vectors must not admit old memories after the switch.
    with store.pool.connection() as conn:
        inbound_ground_backfill._refresh_claim_embeddings(
            conn, embedder, embedder.model, limit=64, include_memories=True
        )
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory" if core else "")
    refresh = Mock(wraps=inbound_ground_backfill._refresh_claim_embeddings)
    next_claim = Mock(wraps=inbound_ground_backfill._next_claim)
    monkeypatch.setattr(inbound_ground_backfill, "_refresh_claim_embeddings", refresh)
    monkeypatch.setattr(inbound_ground_backfill, "_next_claim", next_claim)

    result = inbound_ground_backfill.run_inbound_ground_backfill_pass(
        store, embedder=embedder, verify_fn=Mock(), limit=10
    )

    assert result["claims_visited"] == (1 if core else 2)
    assert result["pairs_checked"] == 0
    assert refresh.call_args.kwargs["include_memories"] is (not core)
    visited = next_claim.call_args.kwargs["visited"]
    assert set(visited) == ({finding} if core else {finding, memory})


@pytest.mark.db
@pytest.mark.parametrize("state", ["live", "retired", "other-kind", "missing"])
def test_triage_checks_core_memory_and_records_concern_in_comment(
    core_store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    row = content.put("memory", text="Memory under review")
    memory = row.id
    if state == "retired":
        successor = content.put("memory", text="Successor memory")
        content.retire(memory, replaced_by=successor.id)
    elif state == "other-kind":
        memory = content.put("tag", title="Unrelated tag").id
    elif state == "missing":
        memory += 1_000_000
    legacy = Mock(side_effect=AssertionError("old memory lookup used"))
    monkeypatch.setattr(gripe_triage.todorow_identity, "live_memory", legacy)
    monkeypatch.setenv("PRECIS_TRIAGE_DEPLOYED_HISTORY", "/nonexistent-history")
    _light(core_store)
    gripe = _gripe(core_store, f"me{memory}: the prose is stale")
    get = Mock(wraps=content.get)
    monkeypatch.setattr(content, "get", get)

    _run(core_store, _llm({"verdicts": [_verdict(gripe, fix="memory")]}))

    live = state == "live"
    assert ("project:memory" in _open_tag_values(core_store, gripe)) is live
    comments = "\n".join(_comments(core_store, gripe))
    assert (f"concerns memory me{memory}" in comments.splitlines()) is live
    if live:
        assert f"because it complains about memory me{memory}" in comments
    assert not any(
        edge.relation == "raises-concern-about"
        for edge in core_store.links_for(gripe, direction="out")
    )
    get.assert_called_once_with(memory, follow=False, mark=None)
    assert isinstance(api.bind, Mock)
    api.bind.assert_called_once_with(content_db, actor=jobapi.WORKER_ACTOR)
    legacy.assert_not_called()


@pytest.mark.db
def test_triage_legacy_memory_keeps_concern_link(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    monkeypatch.setenv("PRECIS_TRIAGE_DEPLOYED_HISTORY", "/nonexistent-history")
    bind = Mock(side_effect=AssertionError("core content bound"))
    monkeypatch.setattr(api, "bind", bind)
    _light(store)
    memory = store.insert_ref(kind="memory", slug=None, title="Old prose").id
    gripe = _gripe(store, f"me{memory}: the prose is stale")

    _run(store, _llm({"verdicts": [_verdict(gripe, fix="memory")]}))

    assert "project:memory" in _open_tag_values(store, gripe)
    assert [
        edge.dst_ref_id
        for edge in store.links_for(gripe, direction="out")
        if edge.relation == "raises-concern-about"
    ] == [memory]
    assert f"concerns memory me{memory}" not in "\n".join(_comments(store, gripe))
    bind.assert_not_called()


@pytest.mark.db
@pytest.mark.parametrize("core", [False, True])
def test_conventions_rules_follow_layout(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    core: bool,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory" if core else "")
    if core:
        monkeypatch.setattr(store, "tx", Mock(side_effect=AssertionError("read/write")))
        monkeypatch.setattr(
            conventions, "_rules_plan", Mock(side_effect=AssertionError("rules read"))
        )

    report = conventions.import_conventions(store, conventions.default_manifest())

    if core:
        assert report == conventions.ConventionsReport()
        assert capsys.readouterr().out.strip() == api.stood_down(
            "memory", "conventions rules import"
        )
    else:
        assert report.created > 0 and report.edges_added > 0
        assert capsys.readouterr().out == ""
        assert (
            conventions.import_conventions(
                store, conventions.default_manifest()
            ).created
            == 0
        )


def test_conventions_cli_stands_down_before_connecting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    connect = Mock(side_effect=AssertionError("database connection"))
    monkeypatch.setattr(Store, "connect", connect)

    conventions.run(argparse.Namespace(manifest=None))

    connect.assert_not_called()
    assert capsys.readouterr().out.strip() == api.stood_down(
        "memory", "conventions rules import"
    )


@pytest.mark.parametrize("core", [False, True])
def test_design_tree_lane_keeps_finding(
    monkeypatch: pytest.MonkeyPatch, core: bool
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory" if core else "")
    store = Mock(spec=Store)
    store.tx.return_value = nullcontext(Mock())
    monkeypatch.setattr(conventions, "_lock", Mock())
    monkeypatch.setattr(conventions, "_dtree_plan", Mock(return_value=([], [])))
    converge = Mock()
    monkeypatch.setattr(conventions, "_converge", converge)

    conventions.import_conventions(store, "design-tree")

    converge.assert_called_once()
    assert converge.call_args.args[4:6] == ("finding", "design-conventions")


@pytest.mark.db
@pytest.mark.parametrize("core", [False, True])
def test_mention_scan_excludes_only_core_memory(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    core: bool,
) -> None:
    target = store.insert_ref(kind="finding", slug=None, title="Evidence")
    memory = store.insert_ref(kind="memory", slug=None, title=f"Read fi{target.id}")
    paper = store.insert_ref(kind="paper", slug="mention-source", title="Paper")
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory" if core else "")

    result = mention_backfill.backfill_mentions(store, apply=True)

    assert result.scanned["memory"] == (0 if core else 1)
    assert result.scanned["paper"] == 1
    assert result.written["memory"] == (0 if core else 1)
    assert len(store.links_for(memory.id, direction="out")) == (0 if core else 1)
    assert store.links_for(paper.id, direction="out") == []
    if core:
        monkeypatch.setattr(
            store.pool, "connection", Mock(side_effect=AssertionError("scan query"))
        )
    explicit = mention_backfill.backfill_mentions(store, kind="memory", apply=True)
    assert explicit.scanned["memory"] == (0 if core else 1)
    assert capsys.readouterr().out.strip() == (
        api.stood_down("memory", "mention backfill") if core else ""
    )


@pytest.mark.db
@pytest.mark.parametrize("core", [False, True])
def test_purge_count_and_delete_exclude_only_core_memory(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    core: bool,
) -> None:
    memory = store.insert_ref(kind="memory", slug=None, title="Retired memory")
    paper = store.insert_ref(kind="paper", slug="retired-paper", title="Retired paper")
    for ref in (memory, paper):
        store.retire_ref(ref.id)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory" if core else "")
    monkeypatch.setattr(api, "is_copied", lambda store: False)

    for dry_run in (True, False):
        assert maintenance._purge_soft_deleted(
            store=store, older_than_days=0, dry_run=dry_run
        ) == (1 if core else 2)

    assert store.get_ref(kind="paper", id=paper.id, include_deleted=True) is None
    assert (
        store.get_ref(kind="memory", id=memory.id, include_deleted=True) is not None
    ) is core
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == (2 if core else 0)
    if core:
        assert all("delete is a retire" in line for line in lines)
        assert all("not purged here" in line for line in lines)


@pytest.mark.parametrize("core", [False, True])
@pytest.mark.parametrize("dry_run", [False, True])
def test_copied_purge_returns_before_counting(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    core: bool,
    dry_run: bool,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory" if core else "")
    store = Mock(spec=Store)
    store.pool.connection.side_effect = AssertionError("old tables accessed")
    copied = Mock(return_value=True)
    monkeypatch.setattr(api, "is_copied", copied)

    assert (
        maintenance._purge_soft_deleted(
            store=store, older_than_days=30, dry_run=dry_run
        )
        == 0
    )

    copied.assert_called_once_with(store)
    store.pool.connection.assert_not_called()
    assert "old tables are read-only after the copy" in capsys.readouterr().out
