"""gr768516: the close-the-loop recipe in ``precis-memory-help``.

Every literal call the section prescribes is admitted as written once
real ids are substituted: the scoped searches, the fisheye filed check,
the provenance ``derived-from`` link on the exact cached handle the read
returned, the ``put`` create citing its cache, the anchored edit, and the
hub ``part-of`` filing.

The ungated agent writes every edge directly. Under a machine-writer
context (``generated`` origin + a model identity — the
``_links_ops._machine_edge_admission`` gate) the same calls obey the
contract the section states: ``derived-from`` needs the machine evidence
meta, ``part-of`` comes back as a garden-proposal receipt only through
``link()`` (``put(link=…)`` has no proposal door), and ``related-to`` is
human-only outright — which is why the recipe files the second context
as a ``[handle]`` body mention for an ungated writer only, proven here to
materialise the edge ungated and to land no edge under a machine writer,
where the refused mention stops the sync.
"""

from __future__ import annotations

import uuid
from contextlib import AbstractContextManager
from typing import Any

import pytest

from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.store.revision_context import RevisionContext, revision_context
from precis.store.types import ChunkInsert, Tag
from precis.utils.handle_registry import format_handle


def _machine() -> AbstractContextManager[RevisionContext]:
    """The machine-writer context: converted origin + a model identity."""
    return revision_context(
        "close-the-loop test",
        model="test-model",
        trust_origin="generated",
        trust_actor_type="agent",
    )


_ANNOTATION: dict[str, Any] = {
    "model": "test-model",
    "prompt_version": "v1",
    "run_id": "run-1",
    "why": "the cached read is the source of the claim",
}


_SLUG_KINDS = ("paper", "web", "websearch", "perplexity-research", "youtube")


def _ref(store: Store, kind: str, title: str, slug: str | None = None) -> int:
    if kind in _SLUG_KINDS and slug is None:
        slug = f"me-{uuid.uuid4().hex[:10]}"
    return int(store.insert_ref(kind=kind, slug=slug, title=title, meta={}).id)


_CACHE_PASSAGE = "The scheduler retries after a missed heartbeat."


def _cached_source(
    store: Store, kind: str, *, slug: str, cache_meta: dict[str, Any] | None = None
) -> int:
    ref, _ = store.put_cache_entry(
        kind=kind,
        slug=slug,
        title=slug,
        body_blocks=[
            ChunkInsert(ord=0, text="Scheduler overview."),
            ChunkInsert(ord=1, text=_CACHE_PASSAGE),
        ],
        provider=kind if kind in {"web", "youtube"} else "perplexity",
        request_hash=slug,
        ttl_seconds=None,
        cache_meta=cache_meta or {},
    )
    return ref.id


def _paper_pin(store: Store) -> str:
    """A live, readable chunk handle — the evidence-pin shape the machine
    contract resolves and sha-checks."""
    paper = _ref(store, "paper", "Methods paper")
    (chunk,) = store.chunks.insert_chunks(
        paper, [ChunkInsert(ord=0, text="The functional was PBE+U.", meta={})]
    )
    return f"pc{chunk.id}"


def _meta(pin: str) -> dict[str, Any]:
    return {"evidence": [pin], **_ANNOTATION}


def _link_row(store: Store, src: int, dst: int, relation: str) -> Any:
    with store.pool.connection() as conn:
        return conn.execute(
            "SELECT link_id, meta FROM links "
            "WHERE src_ref_id = %s AND dst_ref_id = %s AND relation = %s",
            (src, dst, relation),
        ).fetchone()


def _memory_title(store: Store, title: str) -> int | None:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT ref_id FROM refs WHERE kind = 'memory' AND title = %s",
            (title,),
        ).fetchone()
    return int(row[0]) if row else None


def test_space_scoped_searches_accepted(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """The finding and its hub are discoverable in the chosen space."""
    title = "Scheduler heartbeat stalls"
    space = "SPACE:repo-dev"
    hub_title = "Scheduler hub"
    out = runtime_with_store.dispatch(
        "put",
        {
            "kind": "memory",
            "title": hub_title,
            "text": "Scheduler design and operations.",
            "tags": [space, "section:index"],
        },
    )
    assert "[error:" not in out, out
    hub = _memory_title(store, hub_title)
    assert hub is not None
    out = runtime_with_store.dispatch(
        "put",
        {"kind": "memory", "title": title, "text": title, "tags": [space]},
    )
    assert "[error:" not in out, out
    mem = _memory_title(store, title)
    assert mem is not None
    out = runtime_with_store.dispatch(
        "search",
        {"kind": "memory", "tags": [space], "q": "heartbeat"},
    )
    assert f"## memory {mem}:" in out, out
    out = runtime_with_store.dispatch(
        "search",
        {
            "kind": "memory",
            "q": "scheduler",
            "tags": [space, "section:index"],
        },
    )
    assert f"## memory {hub}:" in out, out
    out = runtime_with_store.dispatch(
        "search",
        {"kind": "memory", "q": "scheduler", "tags": [space]},
    )
    assert f"## memory {hub}:" in out, out


def test_fisheye_filed_check_accepted(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    mem = _ref(store, "memory", "an earlier note")
    hub = _ref(store, "memory", "the live parent")
    store.add_link(src_ref_id=mem, dst_ref_id=hub, relation="part-of")
    out = runtime_with_store.dispatch(
        "get",
        {"kind": "memory", "id": f"me{mem}", "extent": "fisheye+1hop"},
    )
    parts = out.split("Parts:", 1)[1].split("\n\n", 1)[0]
    assert f"part-of: me{hub}" in parts, out


def test_provenance_link_on_the_cached_handle(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """``link(..., target='wb<id>', rel='derived-from')`` — the ungated
    agent call writes the edge directly."""
    mem = _ref(store, "memory", "the recorded claim")
    web = _ref(store, "web", "the fetched page")
    out = runtime_with_store.dispatch(
        "link",
        {
            "kind": "memory",
            "id": f"me{mem}",
            "target": f"wb{web}",
            "rel": "derived-from",
        },
    )
    assert "[error:" not in out, out
    assert _link_row(store, mem, web, "derived-from") is not None


@pytest.mark.parametrize(
    ("kind", "slug"),
    [
        ("web", "scheduler-reference"),
        ("websearch", "scheduler-results"),
        ("perplexity-research", "scheduler-research"),
        ("youtube", "dQw4w9WgXcQ"),
    ],
)
def test_provenance_link_under_a_machine_writer(
    runtime_with_store: PrecisRuntime, store: Store, kind: str, slug: str
) -> None:
    """The cached read supplies both the provenance target and the evidence."""
    mem = _ref(store, "memory", "Scheduler retries missed heartbeats")
    source = _cached_source(store, kind, slug=slug)
    handle = format_handle(kind, source)
    read = runtime_with_store.dispatch(
        "get", {"kind": kind, "id": handle, "q": "missed heartbeat"}
    )
    assert f"{slug}~1" in read and _CACHE_PASSAGE in read, read

    args = {
        "kind": "memory",
        "id": f"me{mem}",
        "target": handle,
        "rel": "derived-from",
    }
    with _machine():
        for evidence in (handle, f"{handle}~0..1", f"{handle}~2"):
            out = runtime_with_store.dispatch("link", {**args, "meta": _meta(evidence)})
            assert "machine-edge-no-evidence" in out, out
            assert _link_row(store, mem, source, "derived-from") is None
        out = runtime_with_store.dispatch(
            "link", {**args, "meta": _meta(f"{handle}~1")}
        )
    assert "[error:" not in out, out
    row = _link_row(store, mem, source, "derived-from")
    assert row is not None and row[1]["evidence"] == [f"{handle}~1"]


def test_withheld_cache_passage_is_not_admitted(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    mem = _ref(store, "memory", "the recorded claim")
    source = _cached_source(
        store, "web", slug="withheld", cache_meta={"inject": {"verdict": "high"}}
    )
    with _machine():
        out = runtime_with_store.dispatch(
            "link",
            {
                "kind": "memory",
                "id": f"me{mem}",
                "target": f"wb{source}",
                "rel": "derived-from",
                "meta": _meta(f"wb{source}~1"),
            },
        )
    assert "machine-edge-no-evidence" in out, out
    assert _link_row(store, mem, source, "derived-from") is None


def test_put_create_citing_the_cache(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """The create the recipe delegates to the distil example:
    ``put(..., link='perplexity-research:<slug>', rel='derived-from')``."""
    src = _ref(
        store, "perplexity-research", "mechanism-of-noxrr", slug="mechanism-of-noxrr"
    )
    title = f"distilled note {uuid.uuid4().hex}"
    out = runtime_with_store.dispatch(
        "put",
        {
            "kind": "memory",
            "title": title,
            "text": "Distilled mechanism: three-electron pathway.",
            "tags": ["SPACE:research", "topic:noxrr", "confidence-moderate"],
            "link": "perplexity-research:mechanism-of-noxrr",
            "rel": "derived-from",
        },
    )
    assert "[error:" not in out, out
    mem = _memory_title(store, title)
    assert mem is not None
    assert _link_row(store, mem, src, "derived-from")


def test_put_create_under_a_machine_writer(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """The creation edge obeys the same contract: the five edge keys ride
    ``meta=`` on the put and land on the edge, not the memory."""
    src = _cached_source(store, "perplexity-research", slug="scheduler-research")
    pin = f"rr{src}~1"
    bare_title = f"bare {uuid.uuid4().hex}"
    titled = f"contract {uuid.uuid4().hex}"
    with _machine():
        out = runtime_with_store.dispatch(
            "put",
            {
                "kind": "memory",
                "title": bare_title,
                "text": "The scheduler retries missed heartbeats.",
                "link": f"rr{src}",
                "rel": "derived-from",
            },
        )
        assert "machine-edge-no-evidence" in out, out
        assert _memory_title(store, bare_title) is None
        out = runtime_with_store.dispatch(
            "put",
            {
                "kind": "memory",
                "title": titled,
                "text": "The scheduler retries missed heartbeats.",
                "link": f"rr{src}",
                "rel": "derived-from",
                "meta": _meta(pin),
            },
        )
    assert "[error:" not in out, out
    mem = _memory_title(store, titled)
    assert mem is not None
    row = _link_row(store, mem, src, "derived-from")
    assert row is not None and row[1]["run_id"] == _ANNOTATION["run_id"]


def test_anchored_edit_accepted(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    title = f"the recorded claim {uuid.uuid4().hex}"
    out = runtime_with_store.dispatch(
        "put",
        {"kind": "memory", "title": title, "text": "The barrier is about 0.4 eV."},
    )
    assert "[error:" not in out, out
    mem = _memory_title(store, title)
    assert mem is not None
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "memory",
            "id": f"me{mem}",
            "mode": "find-replace",
            "find": "0.4 eV",
            "text": "0.35 eV",
        },
    )
    assert "[error:" not in out, out


def test_part_of_filing(runtime_with_store: PrecisRuntime, store: Store) -> None:
    """``link(rel='part-of')`` to the hub: a direct write for the ungated
    agent; a garden proposal receipt under a machine writer; refused for
    the machine writer that omits the contract."""
    hub = _ref(store, "memory", "the topical hub")
    store.add_tag(hub, Tag.open("section:index"), set_by="agent")
    source = _cached_source(store, "websearch", slug="scheduler-results")
    pin = f"wx{source}~1"

    mem1 = _ref(store, "memory", "note one")
    out = runtime_with_store.dispatch(
        "link",
        {"kind": "memory", "id": f"me{mem1}", "target": f"me{hub}", "rel": "part-of"},
    )
    assert "[error:" not in out, out
    assert _link_row(store, mem1, hub, "part-of") is not None

    mem2 = _ref(store, "memory", "Scheduler retries missed heartbeats")
    with _machine():
        out = runtime_with_store.dispatch(
            "link",
            {
                "kind": "memory",
                "id": f"me{mem2}",
                "target": f"me{hub}",
                "rel": "part-of",
            },
        )
        assert "machine-edge-structural" in out, out
        out = runtime_with_store.dispatch(
            "link",
            {
                "kind": "memory",
                "id": f"me{mem2}",
                "target": f"me{hub}",
                "rel": "part-of",
                "meta": _meta(pin),
            },
        )
    assert "proposed" in out and "garden proposal" in out, out
    assert _link_row(store, mem2, hub, "part-of") is None


def test_put_part_of_has_no_proposal_door(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """A structural ``rel=`` on ``put(link=…)`` is refused outright for a
    machine writer — the recipe files the hub edge with ``link()``."""
    hub = _ref(store, "memory", "the topical hub")
    store.add_tag(hub, Tag.open("section:index"), set_by="agent")
    title = f"filed on create {uuid.uuid4().hex}"
    with _machine():
        out = runtime_with_store.dispatch(
            "put",
            {
                "kind": "memory",
                "title": title,
                "text": "A note filed at mint.",
                "link": f"me{hub}",
                "rel": "part-of",
                "meta": _meta(_paper_pin(store)),
            },
        )
    assert "machine-edge-structural" in out, out
    assert _memory_title(store, title) is None


def test_related_to_is_human_only_for_a_machine_writer(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    mem = _ref(store, "memory", "note")
    other = _ref(store, "memory", "the second context")
    with _machine():
        out = runtime_with_store.dispatch(
            "link",
            {
                "kind": "memory",
                "id": f"me{mem}",
                "target": f"me{other}",
                "rel": "related-to",
                "meta": _meta(_paper_pin(store)),
            },
        )
        assert "machine-edge-human-only" in out, out
    assert _link_row(store, mem, other, "related-to") is None


def test_handle_mention_materialises_related_to(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """The recipe's second-context route: a ``[handle]`` in the body
    materialises the ``related-to`` edge for an ungated writer."""
    other = _ref(store, "memory", "the second context")
    title = f"mentions {uuid.uuid4().hex}"
    out = runtime_with_store.dispatch(
        "put",
        {
            "kind": "memory",
            "title": title,
            "text": f"A finding that leans on [me{other}] for context.",
        },
    )
    assert "[error:" not in out, out
    mem = _memory_title(store, title)
    assert mem is not None
    assert _link_row(store, mem, other, "related-to") is not None


def test_machine_writer_handle_mention_lands_no_related_to(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """The machine recipe names a runner-up context in plain prose, never
    as a ``[handle]`` mention: the mention sync's ``related-to`` add is
    human-only, the refusal stops the sync, and no edge lands (the put
    itself still succeeds — the sync is best-effort)."""
    other = _ref(store, "memory", "the second context")
    title = f"machine mention {uuid.uuid4().hex}"
    with _machine():
        out = runtime_with_store.dispatch(
            "put",
            {
                "kind": "memory",
                "title": title,
                "text": f"A finding that leans on [me{other}] for context.",
            },
        )
    assert "[error:" not in out, out
    mem = _memory_title(store, title)
    assert mem is not None
    assert _link_row(store, mem, other, "related-to") is None
