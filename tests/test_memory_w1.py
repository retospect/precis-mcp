"""Review prompt captures follow memory's selected content layout."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content

import precis.content as api
from precis import jobapi
from precis.store import Store
from precis.testing.content import seed_created_at
from precis.utils.llm.router import LlmResult, Tier
from precis.utils.prompt import Block, Layer
from precis.workers import review, sweeper
from precis.workers.deep_review import DEEP_REVIEW
from precis.workers.structural import STRUCTURAL

BLOCKS = [Block(id="review.body", layer=Layer.VARIABLE, text="Review context")]
CAPTURE_KEYS = {"assembled_context", "assembled_context_at"}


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


@pytest.fixture
def review_stubs(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Keep the review driver and digest writer, replacing unrelated work."""
    monkeypatch.setattr(review, "_gate_enabled", lambda env: True)
    monkeypatch.setattr(review, "skip_if_high_load", lambda name: False)
    monkeypatch.setattr(review, "_recent_digest_exists", lambda *args: False)
    monkeypatch.setattr(review, "_recent_failure", lambda *args: False)
    monkeypatch.setattr(review, "_assemble_reviewer_blocks", lambda *args: BLOCKS)
    monkeypatch.setattr(review, "_mcp_config_path", lambda: None)
    monkeypatch.setattr(review.agentlog, "open_run", Mock(return_value=1))
    monkeypatch.setattr(review.agentlog, "close_run", Mock())
    monkeypatch.setattr(
        review,
        "route",
        Mock(
            return_value=LlmResult(
                text="Review findings with supporting evidence. " * 20,
                cost_usd=0.01,
                turns_used=1,
                model="test-model",
                tier=Tier.FRONTIER,
            )
        ),
    )
    for name in (
        "_resolve_empty_pass_alert",
        "_resolve_tool_starved_alert",
        "_retire_prior_markers",
    ):
        monkeypatch.setattr(review, name, Mock())
    old_capture = Mock(side_effect=AssertionError("legacy capture called"))
    monkeypatch.setattr(review, "persist_assembled_context", old_capture)
    return old_capture


@pytest.mark.db
@pytest.mark.parametrize("reviewer", [STRUCTURAL, DEEP_REVIEW])
def test_review_writes_capture_with_digest(
    core_store: Store,
    content: Content,
    review_stubs: Mock,
    monkeypatch: pytest.MonkeyPatch,
    reviewer: review.Reviewer,
) -> None:
    writer = Mock(wraps=api.put_system)
    monkeypatch.setattr(api, "put_system", writer)

    result = review.run_review_pass(reviewer, core_store)

    assert (result.claimed, result.ok, result.failed) == (1, 1, 0)
    rows = content.find(types="memory", tags=[reviewer.digest_tag])
    assert isinstance(rows, list) and len(rows) == 1
    data = rows[0].data
    assert isinstance(data, dict)
    assert data["assembled_context"] == [
        {"id": "review.body", "layer": "variable", "text": "Review context"}
    ]
    stamp = data["assembled_context_at"]
    assert isinstance(stamp, str)
    assert datetime.fromisoformat(stamp).utcoffset() == timedelta(0)
    assert data[f"{reviewer.meta_prefix}cost_usd"] == 0.01
    assert data[f"{reviewer.meta_prefix}date"]
    writer.assert_called_once()
    assert writer.call_args.kwargs["meta"].keys() >= CAPTURE_KEYS
    review_stubs.assert_not_called()


@pytest.mark.db
def test_capture_failure_still_writes_digest(
    core_store: Store,
    content: Content,
    review_stubs: Mock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        review, "assembled_context_meta", Mock(side_effect=ValueError("bad capture"))
    )

    result = review.run_review_pass(STRUCTURAL, core_store)

    assert result.ok == 1 and result.failed == 0
    rows = content.find(types="memory", tags=[STRUCTURAL.digest_tag])
    assert isinstance(rows, list) and len(rows) == 1
    data = rows[0].data
    assert isinstance(data, dict) and CAPTURE_KEYS.isdisjoint(data)
    assert data[f"{STRUCTURAL.meta_prefix}date"]
    assert "failed to capture assembled context" in caplog.text
    review_stubs.assert_not_called()


@pytest.mark.db
@pytest.mark.parametrize("on_run", [False, True])
def test_reap_only_old_digest_captures(
    core_store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    on_run: bool,
) -> None:
    monkeypatch.setattr(jobapi, "on_run", lambda: on_run)
    monkeypatch.setenv("PRECIS_TRANSCRIPT_RETENTION_DAYS", "30")
    old_transcripts = Mock(return_value=2)
    old_captures = Mock(return_value=3)
    run_sweep = Mock(return_value=5)
    monkeypatch.setattr(sweeper.jobrow_keys, "drop_old_transcripts", old_transcripts)
    monkeypatch.setattr(sweeper.jobrow_keys, "drop_old_assembled_context", old_captures)
    monkeypatch.setattr(sweeper.jobrun, "sweep", run_sweep)
    capture: dict[str, Any] = {
        "assembled_context": [],
        "assembled_context_at": datetime.now(UTC).isoformat(),
        "keep": "digest metadata",
    }
    old = []
    for reviewer in (STRUCTURAL, DEEP_REVIEW):
        for keys in (CAPTURE_KEYS, {"assembled_context"}, {"assembled_context_at"}):
            row = content.put(
                "memory",
                text="Old review digest",
                tags=[reviewer.digest_tag],
                data={key: value for key, value in capture.items() if key in keys}
                | {"keep": capture["keep"]},
            )
            seed_created_at(content_db, row.id, datetime.now(UTC) - timedelta(days=40))
            old.append(row.id)
    fresh = content.put(
        "memory", text="Recent digest", tags=[STRUCTURAL.digest_tag], data=capture
    )
    ordinary = content.put("memory", text="Ordinary memory", data=capture)
    seed_created_at(content_db, ordinary.id, datetime.now(UTC) - timedelta(days=40))
    empty = content.put(
        "memory", text="Uncaptured digest", tags=[STRUCTURAL.digest_tag]
    )
    seed_created_at(content_db, empty.id, datetime.now(UTC) - timedelta(days=40))
    find = Mock(wraps=content.find)
    monkeypatch.setattr(content, "find", find)

    assert sweeper._gc_transcripts(core_store) == 5 + len(old)

    for row in content.get(old, mark=None):
        assert row.data == {"keep": "digest metadata"}
    assert content.get(fresh.id, mark=None)[0].data == capture
    assert content.get(ordinary.id, mark=None)[0].data == capture
    assert content.get(empty.id, mark=None)[0].data is None
    for call in find.call_args_list:
        assert call.kwargs["types"] == "memory"
        assert "where" not in call.kwargs
        assert call.kwargs["until"].tzinfo == UTC
    assert {call.kwargs["tags"][0] for call in find.call_args_list} == {
        STRUCTURAL.digest_tag,
        DEEP_REVIEW.digest_tag,
    }
    assert isinstance(api.bind, Mock)
    api.bind.assert_called_once_with(content_db, actor=jobapi.WORKER_ACTOR)
    if on_run:
        old_transcripts.assert_not_called()
        old_captures.assert_not_called()
        run_sweep.assert_called_once()
    else:
        old_transcripts.assert_called_once_with(content_db, age="30 days")
        old_captures.assert_called_once_with(content_db, age="30 days")
        run_sweep.assert_not_called()


@pytest.mark.db
def test_reap_pages_past_digests_without_capture(
    core_store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobapi, "on_run", lambda: False)
    monkeypatch.setenv("PRECIS_TRANSCRIPT_RETENTION_DAYS", "30")
    monkeypatch.setattr(
        sweeper.jobrow_keys, "drop_old_transcripts", Mock(return_value=0)
    )
    monkeypatch.setattr(
        sweeper.jobrow_keys, "drop_old_assembled_context", Mock(return_value=0)
    )
    captured = content.put(
        "memory",
        text="Oldest captured digest",
        tags=[STRUCTURAL.digest_tag],
        data={"assembled_context": []},
    )
    seed_created_at(content_db, captured.id, datetime.now(UTC) - timedelta(days=50))
    for _ in range(100):
        row = content.put(
            "memory", text="Uncaptured digest", tags=[STRUCTURAL.digest_tag]
        )
        seed_created_at(content_db, row.id, datetime.now(UTC) - timedelta(days=40))
    find = Mock(wraps=content.find)
    monkeypatch.setattr(content, "find", find)

    assert sweeper._gc_transcripts(core_store) == 1

    assert content.get(captured.id, mark=None)[0].data == {}
    offsets = [
        call.kwargs["offset"]
        for call in find.call_args_list
        if call.kwargs["tags"] == [STRUCTURAL.digest_tag]
    ]
    assert offsets == [0, 100]


def test_legacy_review_keeps_separate_capture(
    review_stubs: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    store = Mock(spec=Store)
    writer = Mock(return_value=1)
    capture = Mock()
    build = Mock(side_effect=AssertionError("core capture built"))
    monkeypatch.setattr(review, "_write_digest", writer)
    monkeypatch.setattr(review, "persist_assembled_context", capture)
    monkeypatch.setattr(review, "assembled_context_meta", build)

    assert review.run_review_pass(STRUCTURAL, store).ok == 1

    writer.assert_called_once()
    capture.assert_called_once_with(store, 1, BLOCKS)
    build.assert_not_called()


def test_legacy_reap_keeps_old_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    monkeypatch.setenv("PRECIS_TRANSCRIPT_RETENTION_DAYS", "30")
    monkeypatch.setattr(jobapi, "on_run", lambda: False)
    conn = Mock()
    store = Mock(spec=Store)
    store.pool.connection.return_value = nullcontext(conn)
    transcripts = Mock(return_value=2)
    captures = Mock(return_value=3)
    bind = Mock(side_effect=AssertionError("core content bound"))
    monkeypatch.setattr(sweeper.jobrow_keys, "drop_old_transcripts", transcripts)
    monkeypatch.setattr(sweeper.jobrow_keys, "drop_old_assembled_context", captures)
    monkeypatch.setattr(api, "bind", bind)

    assert sweeper._gc_transcripts(store) == 5

    transcripts.assert_called_once_with(conn, age="30 days")
    captures.assert_called_once_with(conn, age="30 days")
    conn.commit.assert_called_once()
    bind.assert_not_called()
