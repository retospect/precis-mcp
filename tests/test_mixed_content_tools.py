"""Cross-kind tool requests must work on the first call and after startup."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis.config import PrecisConfig
from precis.content.kinds.todo import TodoHandler
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.testing.content import ACTOR, boot_copied, register_kind_types
from precis.tools import core

pytestmark = pytest.mark.db


@pytest.fixture(params=["ready", "first-call"])
def handles(
    store: Store,
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Iterator[list[str]]:
    register_kind_types(content_db, TodoHandler)
    rows = [
        content.put("memory", title="Saffron note", text="Saffron memory"),
        content.put("todo", title="Saffron task", text="Saffron todo"),
    ]
    with (
        boot_copied(store, content_db, enabled="memory,todo") as hub,
        revision_context(actor=ACTOR),
    ):
        runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
        lazy = request.param == "first-call"
        build = Mock(side_effect=lambda: monkeypatch.setattr(core, "_runtime", runtime))
        monkeypatch.setattr(core, "_build_runtime_locked", build)
        monkeypatch.setattr(core, "_runtime", None if lazy else runtime)
        yield [r.handle for r in rows]
        assert build.call_count == int(lazy)


def test_mixed_get_keeps_both_records_in_the_requested_order(
    handles: list[str],
) -> None:
    result = core.get(id=[*reversed(handles)])
    assert isinstance(result, str), result
    assert "[error:" not in result, result
    assert result.index("Saffron task") < result.index("Saffron note")


def test_unknown_member_does_not_hide_available_records(handles: list[str]) -> None:
    result = core.get(id=[handles[0], "pa999999", handles[1]])
    assert isinstance(result, str), result
    assert (
        result.index("Saffron note")
        < result.index("[error:Unsupported]")
        < result.index("Saffron task")
    )


@pytest.mark.parametrize("kind", [None, "*", "memory,todo", "me,td"])
def test_cross_kind_word_search_retains_content_arguments(
    handles: list[str],
    kind: str | None,
) -> None:
    result = core.search(kind=kind, q="saffron", mode="words", limit=2, offset=0)
    assert isinstance(result, str), result
    assert "[error:" not in result and all(handle in result for handle in handles), (
        result
    )


def test_wrapper_omissions_do_not_hide_explicit_unknown_keys(
    handles: list[str],
) -> None:
    result = core.get(id=[*handles], args={"private_note": None})
    assert isinstance(result, str), result
    assert result.count("[error:BadInput]") == 2 and "private_note" in result
    assert "Saffron" not in result
