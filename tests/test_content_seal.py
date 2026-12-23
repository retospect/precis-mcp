"""Seals use only pinned hashes. Tests use disposable connections and a local verifier."""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record

from precis.content import gate, seals
from precis.content.kinds.memory import MemoryHandler
from precis.content.kinds.seal import SealHandler
from precis.errors import BadInput, Conflict, Denied, NotFound
from precis.store.revision_context import revision_context
from precis.testing.content import ACTOR
from precis.testing.db import connection_dsn
from precis.utils.db import with_tcp_keepalive

pytestmark = pytest.mark.db


def seed(connection: psycopg.Connection[Any]) -> Record:
    """One explicit, pinned seal for shared read and access tests."""
    from precis.docstore.core import pin_seal

    content = Content(connection, actor=ACTOR)
    target = content.put("memory", title="Fact", text="Assertion")
    witness = content.put(
        "seal",
        title="Human witness",
        text="Reviewed",
        data={"level": "human", "of_hash": target.hash.hex()},
    )
    pin_seal(content, witness, target)
    return witness


@pytest.fixture
def doors(
    content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> tuple[MemoryHandler, SealHandler]:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,seal,todo")
    monkeypatch.setattr("precis.content._configured_embedder", lambda conn: None)
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    return MemoryHandler(pool, actor=ACTOR), SealHandler(pool, actor=ACTOR)


def test_seal_revision_and_guards(
    doors: tuple[MemoryHandler, SealHandler], content: Content
) -> None:
    memory, seal = doors
    a = content.put("memory", title="Stable", text="Original", owner="user:a")
    for level, digest in [
        ("human", None),
        ("other", a.hash.hex()),
        ("robo", a.hash.hex()),
    ]:
        with pytest.raises(BadInput):
            seal.put(id=a.id, level=level, expect=digest)
    with pytest.raises(Conflict):
        seal.put(id=a.id, level="human", expect="0" * 64)
    key = seal.put(id=a.id, level="human", expect=a.hash.hex()).ref_id
    assert key and content.get(key)[0].owner == a.owner
    assert seal.put(id=a.id, level="human", expect=a.hash.hex()).ref_id == key
    with pytest.raises(Denied):
        seal.edit(id=key, text="Cannot change")
    with pytest.raises(Denied):
        seal.delete(id=key)
    for remove in (True, False):
        with pytest.raises(BadInput):
            memory.link(id=a.id, rel="seals", target=key, remove=remove)
    with pytest.raises(BadInput):
        memory.put(text="Forged", links=[{"target": key, "rel": "seals"}])
    assert memory.search(sealed="human").result_ids == [a.id]
    assert memory.search(sealed="robo", count=True).result_count == 1
    assert memory.search(q="Original", sealed="human", mode="words").result_ids == [
        a.id
    ]
    memory.edit(id=a.id, text="Edited", expect=a.hash.hex())
    assert memory.search(sealed="stale").result_ids == [a.id]
    with memory._request():
        assert seals.history(memory, a)[a.hash.hex()] == [f"sl{key}"]
    assert f"sl{key}" in memory.get(id=a.id, view="history").body
    with gate.credential(lambda kind, i: kind != "seal"):
        assert f"sl{key}" not in memory.get(id=a.id, view="history").body
    b = content.get(a.id)[0]
    assert b.hash != a.hash
    again = seal.put(id=a.id, level="human", expect=b.hash.hex()).ref_id
    assert again and again != key
    with memory._request():
        assert "(+1 older seal in history)" in seals.expand(
            memory, b, memory._principal()
        )
    memory.edit(id=a.id, text="Original", expect=b.hash.hex())
    assert seal.put(id=a.id, level="human", expect=a.hash.hex()).ref_id == key
    with gate.credential(lambda kind, i: kind != "memory"):
        with pytest.raises(NotFound):
            seal.get(id=key)
        assert not seal.search(count=True).result_count
    content.retire(key)
    assert memory.search(sealed="stale").result_ids == [a.id]


def test_atomic_multi_links_and_robot(
    doors: tuple[MemoryHandler, SealHandler],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory, seal = doors
    task = content.put("todo", text="Task")
    piece = content.put("todo_comment", under=task.id, text="The red ball rolls")
    link = {"target": piece.handle, "rel": "cites"}
    with pytest.raises(NotFound):
        memory.put(text="Bad", links=[link, {"target": 999999, "rel": "cites"}])
    assert content.find(types="memory", count=True) == 0
    with revision_context(model="gpt-6"):
        key = memory.put(
            text="The ball is red",
            links=[link, link],
            link=task.id,
            evidence=[
                {"id": piece.handle, "quote": "red ball", "hash": piece.hash.hex()}
            ],
        ).ref_id
    assert key and len(content.links(key, types="cites")) == 1
    assert len(content.links(key, types="related-to")) == 1
    fact = content.get(key)[0]

    verdict = {
        "outcome": "OK",
        "model": "test",
        "vendor_class": "codex",
        "offering_key": "fake",
    }

    def verify(
        *, prompt: str, exclude_vendors: frozenset[str], store: Any
    ) -> dict[str, str]:
        assert "openai" in exclude_vendors and "codex" in exclude_vendors
        assert piece.hash.hex() in prompt
        return verdict

    monkeypatch.setitem(
        sys.modules, "precis.flow.verification", SimpleNamespace(verify=verify)
    )
    with pytest.raises(Denied):
        seal.put(id=key, level="robo", expect=fact.hash.hex())
    verdict.update(outcome="BLOCK", vendor_class="anthropic")
    with pytest.raises(Denied):
        seal.put(id=key, level="robo", expect=fact.hash.hex())
    assert content.find(types="seal", count=True) == 0
    verdict["outcome"] = "OK"
    assert seal.put(id=key, level="robo", expect=fact.hash.hex()).ref_id
    assert memory.search(sealed="robo").result_ids == [key]
    assert not memory.search(sealed="human").result_ids


def test_concurrent_seals(
    doors: tuple[MemoryHandler, SealHandler],
    content: Content,
    content_db: psycopg.Connection[Any],
) -> None:
    row = content.put("memory", text="Fact")
    content_db.commit()
    dsn = with_tcp_keepalive(connection_dsn(content_db))

    def submit(_: int) -> int | None:
        pool = SimpleNamespace(
            connection=lambda: psycopg.connect(dsn, options="-clock_timeout=5000")
        )
        return (
            SealHandler(pool, actor=ACTOR)
            .put(id=row.id, level="human", expect=row.hash.hex())
            .ref_id
        )

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert len(set(workers.map(submit, range(2)))) == 1
    assert content.find(types="seal", count=True) == 1


def test_recent_lexical(
    doors: tuple[MemoryHandler, SealHandler], content: Content
) -> None:
    memory, _ = doors
    old = content.put("memory", text="Hydrangea hydrangea repeat")
    new = content.put("memory", text="Hydrangea")
    content.put("memory", text="Other result")
    assert memory.search(q="hydrangea", since="5d", sort="recency").result_ids == [
        new.id,
        old.id,
    ]


@pytest.mark.parametrize(
    ("surface", "root_type", "piece_type"),
    [
        ("doc", "paper", "corpus_passage"),
        ("conv", "conv", "conv_turn"),
    ],
)
def test_plugin_evidence_is_scoped_to_authorized_citations(
    doors: tuple[MemoryHandler, SealHandler],
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    surface: str,
    root_type: str,
    piece_type: str,
) -> None:
    from precis.testing.content import register_evidence_types

    register_evidence_types(content_db)
    memory, seal = doors
    root = content.put(root_type, text="Evidence", owner=ACTOR)
    piece = content.put(piece_type, text="The ball is red", under=root.id, owner=ACTOR)
    link = {"target": piece.handle, "rel": "cites"}
    providers: dict[str, Any] = {}

    def provider(name: str) -> Any:
        if name not in providers:
            raise ImportError(name)
        return providers[name]

    monkeypatch.setattr(gate, "import_module", provider)
    with pytest.raises(NotFound):
        memory.put(text="Hidden", links=[link])

    def resolve(conn: Any, call: Any, handle: str) -> dict[str, Any]:
        assert call.actor == ACTOR and handle == piece.handle
        return dict(id=piece.id, head=root.id, type=piece.type, kind=root.type)

    def target(conn: Any, policy: Any, token: str) -> dict[str, Any]:
        assert policy.owner == ACTOR and token == root.handle
        return {"id": root.id}

    providers.update(
        {
            "precis_corpus.read": SimpleNamespace(resolve=resolve),
            "precis_chat.policy": SimpleNamespace(
                Policy=SimpleNamespace(load=lambda: SimpleNamespace(owner=ACTOR))
            ),
            "precis_chat.store": SimpleNamespace(target=target),
        }
    )
    with gate.credential(lambda k, i: k != surface):
        with pytest.raises(NotFound):
            memory.put(text="Denied", links=[link])
    with pytest.raises(NotFound):
        memory.put(text="Unrelated", link=piece.handle)
    with revision_context(model="gpt-6"):
        key = memory.put(
            text="The ball is red",
            links=[link],
            evidence=[{"id": piece.handle, "quote": "red", "hash": piece.hash.hex()}],
        ).ref_id
    assert key and content.links(key, types="cites")[0].dst == piece.id
    fact = content.get(key)[0]
    with seal._request():
        assert seals.evidence(seal, fact).piece == piece.id
        assert not gate.readable(seal._principal(), piece, door=seal)
        providers.clear()
        with pytest.raises(BadInput):
            seals.evidence(seal, fact)
