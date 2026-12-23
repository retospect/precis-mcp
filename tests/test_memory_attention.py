"""What marks a memory read, and which records contribute to a search."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content

import tests.test_content_runtime as _native
from precis.runtime import PrecisRuntime
from precis.testing.content import attention_reads, seed_age

pytestmark = pytest.mark.db

runtime = _native.runtime
call = _native.call


def _has(body: str, handle: str) -> bool:
    return re.search(rf"\b{re.escape(handle)}\b", body) is not None


@pytest.mark.parametrize(
    "extra",
    [
        {},
        *(
            {"view": v}
            for v in (
                "full",
                "summary",
                "keywords",
                "fisheye",
                "meta",
                "links",
                "history",
            )
        ),
    ],
)
def test_one_get_marks_its_record_once_in_any_view(
    runtime: PrecisRuntime,
    content: Content,
    content_db: psycopg.Connection[Any],
    extra: dict[str, str],
) -> None:
    row = content.put("memory", title="Focus", text="Focus body")
    call(runtime, "get", id=row.handle, **extra)
    assert attention_reads(content_db, row.id) == 1


@pytest.mark.parametrize("extra", [{}, {"view": "fisheye"}, {"view": "full"}])
def test_mark_null_and_bad_mark_through_dispatch(
    runtime: PrecisRuntime,
    content: Content,
    content_db: psycopg.Connection[Any],
    extra: dict[str, str],
) -> None:
    row = content.put("memory", text="Body")
    call(runtime, "get", id=row.handle, mark=None, **extra)
    body, failed = runtime.dispatch_with_status(
        "get", {"kind": "memory", "id": row.handle, "mark": "seen", **extra}
    )
    assert failed and "mark must be read or null" in body
    assert attention_reads(content_db, row.id) == 0


def test_reached_records_are_not_marked(
    runtime: PrecisRuntime, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    focus = content.put("memory", title="Focus", text="Focus body")
    near = content.put("memory", title="Near", text="Near body")
    far = content.put("memory", title="Far", text="Far body")
    content.link(focus.id, "cites", near.id)
    content.link(near.id, "cites", far.id)
    call(runtime, "get", id=focus.handle)
    walked = call(runtime, "get", id=focus.handle, view="fisheye", depth=2)
    links = call(runtime, "get", id=focus.handle, view="links")
    assert _has(walked, far.handle) and _has(links, near.handle)
    assert attention_reads(content_db, focus.id) >= 1
    assert attention_reads(content_db, near.id) == 0
    assert attention_reads(content_db, far.id) == 0


def test_search_and_fan_out_never_mark(
    runtime: PrecisRuntime, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    row = content.put("memory", title="Saffron", text="saffron", tags=["topic:attn"])
    for view in (None, "full", "index", "keywords"):
        extra = {"view": view} if view else {}
        found = call(
            runtime, "search", q="saffron", mode="words", tags=["topic:attn"], **extra
        )
        assert _has(found, row.handle)
    assert call(runtime, "search", count=True, tags=["topic:attn"]) == "1"
    hits = runtime.hub.sibling("memory").search_hits(q="saffron", mode="lexical")
    assert row.id in {hit.ref_id for hit in hits}
    assert attention_reads(content_db, row.id) == 0


def test_read_preserves_revision_history(
    runtime: PrecisRuntime, content: Content
) -> None:
    row = content.put("memory", title="Title", text="Body")
    before = content.get(row.id, mark=None)[0]
    changes = len(content.history(row.id))
    call(runtime, "get", id=row.handle)
    call(runtime, "get", id=row.handle, view="fisheye")
    after = content.get(row.id, mark=None)[0]
    assert (after.hash, after.edited_by) == (before.hash, before.edited_by)
    assert len(content.history(row.id)) == changes


def test_a_refused_read_marks_nothing(
    runtime: PrecisRuntime, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    row = content.put("memory", text="Retired body")
    content.retire(row.id)
    body, failed = runtime.dispatch_with_status(
        "get", {"kind": "memory", "id": row.handle}
    )
    assert failed and "Gone" in body
    assert attention_reads(content_db, row.id) == 0


def test_search_window_excludes_records_created_outside_it(
    runtime: PrecisRuntime, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    old = content.put("memory", title="Old", text="saffron", tags=["topic:win"])
    new = content.put("memory", title="New", text="saffron", tags=["topic:win"])
    seed_age(content_db, record=old.id, by=timedelta(days=400))
    now = datetime.now(UTC)
    recent = {"since": (now - timedelta(days=30)).isoformat(), "tags": ["topic:win"]}
    early = {"until": (now - timedelta(days=200)).isoformat(), "tags": ["topic:win"]}
    found = call(runtime, "search", q="saffron", mode="words", **recent)
    assert _has(found, new.handle) and not _has(found, old.handle)
    assert call(runtime, "search", count=True, **recent) == "1"
    found = call(runtime, "search", q="saffron", mode="words", **early)
    assert _has(found, old.handle) and not _has(found, new.handle)


def test_a_batch_get_marks_each_named_record_once(
    runtime: PrecisRuntime, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    rows = [content.put("memory", text=t) for t in ("First", "Second")]
    call(runtime, "get", id=[rows[0].handle, "me999999999", rows[1].handle])
    assert [attention_reads(content_db, r.id) for r in rows] == [1, 1]


def test_semantic_search_without_embedder_is_never_a_silent_miss(
    runtime: PrecisRuntime, content: Content
) -> None:
    row = content.put("memory", title="Saffron", text="saffron")
    body, failed = runtime.dispatch_with_status(
        "search", {"kind": "memory", "q": "saffron", "mode": "meaning"}
    )
    assert failed or _has(body, row.handle), body
