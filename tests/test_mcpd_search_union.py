"""One globally ranked page across core content and opted-in families."""

from __future__ import annotations

import re
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast

import psycopg
import pytest
from mcp.types import CallToolResult
from mcp_dispatch import Plugin, searches
from mcp_dispatch_pg import Content

import precis.content as api
from precis.config import PrecisConfig
from precis.content import gate
from precis.content.handler import ConnectionSource
from precis.content.kinds.memory import MemoryHandler
from precis.dispatch import Hub
from precis.mcpd.host import Host, build_dispatch
from precis.runtime import PrecisRuntime
from precis.testing.content import ACTOR
from precis.tools import core as runtime
from precis.utils.search_merge import SearchHit


class Documents(Plugin):
    """Local holdings."""

    search_types = ("paper",)

    @searches(kinds=["doc"])
    def search(
        self,
        call: Any,
        *,
        q: str,
        types: str = "doc",
        mode: str = "lexical",
        limit: int = 10,
        offset: int = 0,
    ) -> str:
        """Search documents."""
        return "direct documents"

    def search_hits(
        self,
        call: Any,
        *,
        q: str,
        types: str = "doc",
        mode: str = "lexical",
        limit: int = 10,
        offset: int = 0,
    ) -> list[SearchHit]:
        assert types in {"paper", "doc"} and mode == "lexical"
        return [_hit("paper", f"pa{i}", 0.25) for i in range(offset, offset + limit)]


class Chat(Plugin):
    """Opt-in chat."""

    def __init__(self) -> None:
        self.called: list[tuple[int, int]] = []

    @searches(kinds=["conv"])
    def search(
        self,
        call: Any,
        *,
        q: str,
        root: str | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> str:
        """Search conversations."""
        return "direct conversations"

    def search_hits(
        self,
        call: Any,
        *,
        q: str,
        root: str | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> list[SearchHit]:
        assert 1 <= limit <= 100
        self.called.append((offset, limit))
        # Permission is checked by the producer before its rank and limit.
        return [_hit("conv", f"ct{i}", 0.5) for i in range(offset, offset + limit)]


def _hit(kind: str, handle: str, score: float) -> SearchHit:
    return SearchHit(score, kind, "text", "visible", uhandle=handle, dedupe_key=handle)


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Host:
    monkeypatch.setattr(runtime, "_runtime", None)
    return Host(build_dispatch({"doc": Documents, "conv": Chat}))


def _handles(answer: str | CallToolResult) -> list[str]:
    assert isinstance(answer, str), answer
    return re.findall(r"^## [0-9]+\. ([a-z0-9]+) ", answer, re.M)


def test_one_ranked_page_and_stable_resume(host: Host) -> None:
    query = {"t": ["*", "conv", "conv"], "q": "find", "limit": 3}
    assert _handles(host.execute("search", query)) == ["ct0", "pa0", "ct1"]
    assert _handles(host.execute("search", {**query, "offset": 3})) == [
        "pa1",
        "ct2",
        "pa2",
    ]
    assert _handles(host.execute("search", {**query, "args": {"offset": 3}})) == [
        "pa1",
        "ct2",
        "pa2",
    ]
    assert _handles(host.execute("search", {**query, "offset": 203})) == [
        "pa101",
        "ct102",
        "pa102",
    ]
    assert host.execute("search", {"t": "conv", "q": "find"}) == "direct conversations"


def test_default_and_filtered_sets(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    chat = host.registry.package("conv").plugin
    assert isinstance(chat, Chat)
    assert _handles(host.execute("search", {"q": "x", "limit": 1})) == ["pa0"]
    assert not chat.called
    query = {"t": "conv,paper", "q": "x", "limit": 2}
    assert _handles(host.execute("search", {**query, "root": "cv1"})) == ["ct0", "ct1"]
    monkeypatch.setattr(
        gate, "principal", lambda: gate.Principal(disabled=frozenset({"conv"}))
    )
    assert _handles(host.execute("search", query)) == ["pa0", "pa1"]
    assert chat.called == [(0, 3)]


@pytest.mark.parametrize(
    "extra",
    [
        {"limit": 0},
        {"offset": -1},
        {"offset": True},
        {"unknown": 1},
        {"args": {"offset": "0"}},
    ],
)
def test_bad_pages_never_reach_a_producer(host: Host, extra: dict[str, Any]) -> None:
    reply = host.execute("search", {"t": "conv,paper", "q": "words", **extra})
    assert isinstance(reply, CallToolResult) and reply.isError
    chat = host.registry.package("conv").plugin
    assert isinstance(chat, Chat) and not chat.called


@pytest.mark.db
def test_real_core_hits_join_plugin_stream_after_visibility(
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use only the deployed memory door, independent of legacy issue fixtures."""
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    monkeypatch.setenv("PRECIS_SEARCH_TRACES", "0")
    monkeypatch.setattr(api, "_configured_embedder", lambda connection: None)
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    memory = MemoryHandler(cast(ConnectionSource, pool), actor=ACTOR)
    hub = Hub(copied_database=True, handlers={"memory": memory})
    server = PrecisRuntime(config=PrecisConfig(), hub=hub)
    monkeypatch.setattr(runtime, "_runtime", server)
    assert server.copied_cross_kind_kinds() == ("memory",)
    host = Host(build_dispatch({"conv": Chat}))
    content = Content(content_db, actor=ACTOR)
    allowed = content.put("memory", title="redwood", text="redwood")
    hidden = content.put("memory", title="redwood", text="redwood")
    with gate.credential(lambda k, i: i != hidden.id):
        for selector in ("memory,conv", ["*", "conv"]):
            answer = host.execute("search", {"t": selector, "q": "redwood", "limit": 2})
            assert set(_handles(answer)) == {allowed.handle, "ct0"}
            assert isinstance(answer, str) and hidden.handle not in answer


def test_explicit_batch_keeps_each_queries_union_together(host: Host) -> None:
    query = {"t": ["*", "conv"], "q": "text", "limit": 2}
    answer = host.execute("search", {"calls": [query, {**query, "offset": 2}]})
    assert isinstance(answer, str) and answer.startswith("2 calls")
    assert _handles(answer) == ["ct0", "pa0", "ct1", "pa1"]
