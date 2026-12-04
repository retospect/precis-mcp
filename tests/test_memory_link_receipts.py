"""Memory edit receipts expose mention-link changes; an edit never removes
a generated mention edge — it keeps it and hints (gr826807)."""

from __future__ import annotations

from typing import Any

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers._memory_link_receipt import MentionSync
from precis.handlers.memory import MemoryHandler
from precis.handlers.todo import TodoHandler
from precis.mcpd.verbcall import render_verb
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.utils import handle_registry
from tests.conftest import id_of


@pytest.fixture
def handler(hub: Hub) -> MemoryHandler:
    return MemoryHandler(hub=hub)


def _memory(handler: MemoryHandler, text: str) -> int:
    return id_of(handler.put(text=text, title="Link receipt fixture").body)


def _body(handler: MemoryHandler, store: Store, ref_id: int) -> str:
    ref = store.get_ref(kind="memory", id=ref_id)
    assert ref is not None
    return handler._body_text(ref)


def _hint(source: int, handles: str, *, dry_run: bool = False, n: int = 1) -> str:
    """The keep-hint one edit receipt carries for its dropped mentions."""
    if n == 1:
        subject, verb, mention, pronoun = (
            "this link",
            "comes" if dry_run else "came",
            "a mention",
            "it",
        )
    else:
        subject = f"these {n} links"
        verb, mention, pronoun = ("come" if dry_run else "came"), "mentions", "them"
    when = "this edit removes" if dry_run else "you just removed"
    return (
        f"{subject} {verb} from {mention} {when}: {handles}. "
        f"Keep {pronoun} (default) or drop {pronoun}: "
        f"{render_verb('link', 'memory', id=source, target='<handle>', rel='related-to', mode='remove')}"
    )


def test_mention_chain_from_target_side(handler: MemoryHandler, store: Store) -> None:
    """gr702998: edits reconcile outgoing mentions without losing incoming ones."""
    first = _memory(handler, "I am 11")
    second = _memory(handler, "I am 12")
    source = _memory(handler, f"I am 13 and [me{first}] and [me{second}]")

    def assert_inbound(target: int, sources: set[int]) -> None:
        links = store.links_for(target, direction="in")
        assert {link.src_ref_id for link in links} == sources
        assert all(link.relation == "related-to" for link in links)
        assert all(link.meta.get("auto") == "mention" for link in links)
        view = handler.get(id=target, view="links", direction="in")
        assert view.result_count == len(sources)
        for ref_id in sources:
            assert f"me{ref_id}" in view.body
        if sources:
            assert "## inbound" in view.body
            assert "related-to" in view.body

    assert_inbound(first, {source})
    assert_inbound(second, {source})
    assert_inbound(source, set())

    handler.edit(id=second, mode="append", text=f" and [me{source}]")
    assert_inbound(first, {source})
    assert_inbound(second, {source})
    assert_inbound(source, {second})

    receipt = handler.edit(id=source, mode="replace", text="I am 13").body
    # gr826807: the rewritten body names neither handle, and both edges
    # stay — the receipt hints instead of dropping them.
    hint_line = next(
        line for line in receipt.splitlines() if "came from mentions" in line
    )
    assert "these 2 links came from mentions you just removed: " in hint_line
    assert f"me{first}" in hint_line
    assert f"me{second}" in hint_line
    assert (
        "Keep them (default) or drop them: "
        f"{render_verb('link', 'memory', id=source, target='<handle>', rel='related-to', mode='remove')}"
    ) in hint_line
    assert_inbound(first, {source})
    assert_inbound(second, {source})
    assert_inbound(source, {second})
    assert handler.get(id=first, view="links").result_count == 1

    # Use a guaranteed absent handle rather than a fixture-dependent me123.
    text = f"I am 13 and [{_DEAD_HANDLE}]"
    receipt = handler.edit(id=source, mode="replace", text=text).body
    assert f"Mention [{_DEAD_HANDLE}] does not resolve to a live ref" in receipt
    assert _body(handler, store, source) == text
    assert {link.dst_ref_id for link in store.links_for(source, direction="out")} == {
        first,
        second,
    }
    assert_inbound(first, {source})
    assert_inbound(second, {source})
    assert_inbound(source, {second})


def test_memory_mention_visible_on_todo_target(
    handler: MemoryHandler, hub: Hub, store: Store
) -> None:
    """Cross-kind mentions appear in the target handler's inbound view."""
    todo = TodoHandler(hub=hub)
    target = id_of(todo.put(text="Mention target").body)
    source = _memory(handler, f"I am 13 and [td{target}]")

    links = store.links_for(target, direction="in")
    assert len(links) == 1
    assert links[0].src_ref_id == source
    assert links[0].relation == "related-to"
    assert links[0].meta.get("auto") == "mention"
    view = todo.get(id=target, view="links", direction="in")
    assert view.result_count == 1
    assert "## inbound" in view.body
    assert "related-to" in view.body
    assert f"me{source}" in view.body


@pytest.mark.parametrize("dry_run", [True, "full"])
def test_preview_hints_at_the_mention_the_edit_removes(
    handler: MemoryHandler, store: Store, dry_run: bool | str
) -> None:
    target = _memory(handler, "Mention target")
    original = f"Evidence: memory:{target}\nKeep this explanation."
    source = _memory(handler, original)
    before_links = store.links_for(source, direction="out")
    before_chunks = store.chunks.list_chunks_for_ref(source)

    receipt = handler.edit(
        id=source,
        mode="find-replace",
        find=f"memory:{target}",
        text="a condensed account",
        dry_run=dry_run,
    ).body

    assert _hint(source, f"me{target}", dry_run=True) in receipt
    assert "would remove" not in receipt
    assert "Links:" not in receipt
    assert store.links_for(source, direction="out") == before_links
    assert store.chunks.list_chunks_for_ref(source) == before_chunks
    assert _body(handler, store, source) == original


@pytest.mark.parametrize("mode", ["find-replace", "replace"])
def test_real_edit_keeps_the_dropped_mention_and_adds_the_new_edge(
    handler: MemoryHandler, store: Store, mode: str
) -> None:
    old = _memory(handler, "Old evidence")
    new = _memory(handler, "New evidence")
    source = _memory(handler, f"Evidence: memory:{old}")
    before = store.links_for(source, direction="out")
    assert [link.dst_ref_id for link in before] == [old]
    args: dict[str, Any] = {"id": source, "mode": mode}
    if mode == "find-replace":
        args.update(find=f"memory:{old}", text=f"memory:{new}")
    else:
        args["text"] = f"Replacement evidence: memory:{new}"

    receipt = handler.edit(**args).body

    assert (
        f"- added related-to me{source} -> me{new} (generated mention edge)"
    ) in receipt
    assert _hint(source, f"me{old}") in receipt
    assert "- removed" not in receipt
    links = store.links_for(source, direction="out")
    assert {link.dst_ref_id for link in links} == {old, new}
    # gr568170: the kept edge's row — and its write-time sha — is untouched.
    kept = next(link for link in links if link.dst_ref_id == old)
    assert kept.id == before[0].id
    assert kept.meta == before[0].meta


def test_hint_drop_call_removes_the_kept_edge(
    handler: MemoryHandler, store: Store
) -> None:
    """The hint's drop call, with the named handle filled in, removes the
    kept edge — removal is this explicit step, never the rewording."""
    target = _memory(handler, "Old evidence")
    source = _memory(handler, f"Evidence memory:{target}")

    receipt = handler.edit(
        id=source, mode="find-replace", find=f"memory:{target}", text="condensed"
    ).body

    assert _hint(source, f"me{target}") in receipt
    assert {link.dst_ref_id for link in store.links_for(source, direction="out")} == {
        target
    }
    handler.link(id=source, target=f"memory:{target}", rel="related-to", mode="remove")
    assert not store.links_for(source, direction="out")


@pytest.mark.parametrize("dry_run", [False, True, "full"])
def test_batch_edit_reports_every_sources_kept_mention_hint(
    handler: MemoryHandler, store: Store, dry_run: bool | str
) -> None:
    """Each batch source keeps its dropped-mention edge, hinted once."""
    target = _memory(handler, "Shared evidence")
    originals = [f"First account memory:{target}", f"Second account memory:{target}"]
    sources = [_memory(handler, body) for body in originals]
    before_links = [store.links_for(source, direction="out") for source in sources]
    before_chunks = [store.chunks.list_chunks_for_ref(source) for source in sources]

    batch_ids: list[str | int] = list(sources)
    receipt = handler.edit(
        id=batch_ids,
        mode="find-replace",
        find=f"memory:{target}",
        text="condensed",
        dry_run=dry_run,
    ).body

    for index, source in enumerate(sources):
        hint = _hint(source, f"me{target}", dry_run=bool(dry_run))
        assert receipt.count(hint) == 1
        assert store.links_for(source, direction="out") == before_links[index]
        if dry_run:
            assert store.chunks.list_chunks_for_ref(source) == before_chunks[index]
            assert _body(handler, store, source) == originals[index]
        else:
            assert _body(handler, store, source) == originals[index].replace(
                f"memory:{target}", "condensed"
            )


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("keep_mention", [False, True])
def test_explicit_edge_is_never_reported_removed(
    handler: MemoryHandler, store: Store, dry_run: bool, keep_mention: bool
) -> None:
    target = _memory(handler, "Explicit evidence")
    source = _memory(handler, "Original note")
    handler.link(
        id=source,
        target=f"memory:{target}",
        rel="related-to",
        meta={"reason": "Retain this provenance independently of prose"},
    )
    handler.edit(id=source, mode="append", text=f"memory:{target}")
    before = store.links_for(source, direction="out")
    assert len(before) == 1
    assert "auto" not in before[0].meta

    receipt = handler.edit(
        id=source,
        mode="find-replace",
        find="Original note" if keep_mention else f"memory:{target}",
        text="Condensed account",
        dry_run=dry_run,
    ).body

    assert "Links:" not in receipt
    assert "came from a mention" not in receipt
    assert "comes from a mention" not in receipt
    assert store.links_for(source, direction="out") == before


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("with_mention", [False, True])
def test_unchanged_links_have_no_receipt_section(
    handler: MemoryHandler, store: Store, dry_run: bool, with_mention: bool
) -> None:
    target = _memory(handler, "Stable evidence")
    original = "Original explanation"
    if with_mention:
        original += f" memory:{target}"
    source = _memory(handler, original)

    receipt = handler.edit(
        id=source,
        mode="find-replace",
        find="Original",
        text="Revised",
        dry_run=dry_run,
    ).body

    assert "Links:" not in receipt
    assert "from a mention" not in receipt
    links = store.links_for(source, direction="out")
    assert {link.dst_ref_id for link in links} == ({target} if with_mention else set())
    assert _body(handler, store, source) == (
        original if dry_run else original.replace("Original", "Revised")
    )


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("mode", ["append", "insert"])
def test_append_and_insert_report_added_mentions(
    handler: MemoryHandler, store: Store, dry_run: bool, mode: str
) -> None:
    target = _memory(handler, "Additional evidence")
    source = _memory(handler, "Existing account")
    args: dict[str, Any] = {
        "id": source,
        "mode": mode,
        "text": f" memory:{target}",
        "dry_run": dry_run,
    }
    if mode == "insert":
        args.update(find="Existing account", where="after")

    receipt = handler.edit(**args).body

    action = "would add" if dry_run else "added"
    assert (
        f"- {action} related-to me{source} -> me{target} (generated mention edge)"
    ) in receipt
    links = store.links_for(source, direction="out")
    assert {link.dst_ref_id for link in links} == (set() if dry_run else {target})
    if dry_run:
        assert _body(handler, store, source) == "Existing account"


@pytest.mark.parametrize("dry_run", [False, True])
def test_ops_receipt_reports_only_final_link_effects(
    handler: MemoryHandler, store: Store, dry_run: bool
) -> None:
    old = _memory(handler, "Initial evidence")
    intermediate = _memory(handler, "Intermediate evidence")
    final = _memory(handler, "Final evidence")
    source = _memory(handler, f"Evidence memory:{old}")
    before = store.links_for(source, direction="out")

    receipt = handler.edit(
        id=source,
        ops=[
            {"find": f"memory:{old}", "text": f"memory:{intermediate}"},
            {"find": f"memory:{intermediate}", "text": f"memory:{final}"},
        ],
        dry_run=dry_run,
    ).body

    add = "would add" if dry_run else "added"
    assert (
        f"- {add} related-to me{source} -> me{final} (generated mention edge)"
    ) in receipt
    assert _hint(source, f"me{old}", dry_run=dry_run) in receipt
    assert f"-> me{intermediate} " not in receipt
    hint_line = next(line for line in receipt.splitlines() if "from a mention" in line)
    assert f"me{intermediate}" not in hint_line
    if dry_run:
        assert store.links_for(source, direction="out") == before
        assert _body(handler, store, source) == f"Evidence memory:{old}"
    else:
        assert {
            link.dst_ref_id for link in store.links_for(source, direction="out")
        } == {old, final}


@pytest.mark.parametrize(
    ("meta", "origin"),
    [
        ({"auto": "mention"}, "generated mention edge"),
        ({"reason": "Source provenance"}, "explicit/provenance edge"),
    ],
)
def test_renderer_distinguishes_generated_and_explicit_edges(
    handler: MemoryHandler,
    store: Store,
    meta: dict[str, str],
    origin: str,
) -> None:
    """Renderer labels retained metadata; this does not change sync policy."""
    source = _memory(handler, "Source account")
    target = _memory(handler, "Supporting account")
    sync = MentionSync(store, source, replace_links=True)
    link = store.add_link(
        src_ref_id=source,
        dst_ref_id=target,
        relation="related-to",
        meta=dict(meta),
    )
    sync.added(link)

    receipt = sync.render()

    assert f"- added related-to me{source} -> me{target} ({origin})" in receipt
    other_origin = (
        "explicit/provenance edge"
        if origin == "generated mention edge"
        else "generated mention edge"
    )
    assert other_origin not in receipt


def test_codeless_target_uses_its_public_address(
    handler: MemoryHandler, store: Store
) -> None:
    target = store.insert_ref(kind="math", slug="receipt-source", title="Source")
    source = _memory(handler, "Evidence math:receipt-source")
    before = store.links_for(source, direction="out")
    assert {link.dst_ref_id for link in before} == {target.id}

    receipt = handler.edit(
        id=source,
        mode="find-replace",
        find="math:receipt-source",
        text="the source account",
    ).body

    assert _hint(source, "math:receipt-source") in receipt
    assert {link.dst_ref_id for link in store.links_for(source, direction="out")} == {
        target.id
    }


def test_chunk_target_hint_preserves_the_selector(
    handler: MemoryHandler, store: Store
) -> None:
    target = _memory(handler, "A source paragraph")
    source = _memory(handler, f"Evidence memory:{target}~0")
    before = store.links_for(source, direction="out")
    assert len(before) == 1
    assert (before[0].dst_ref_id, before[0].dst_ord) == (target, 0)

    receipt = handler.edit(
        id=source,
        mode="find-replace",
        find=f"memory:{target}~0",
        text="a shortened description",
    ).body

    endpoint = handle_registry.try_format("memory", before[0].dst_chunk_id, chunk=True)
    endpoint = endpoint or f"memory:{target}~0"
    assert _hint(source, endpoint) in receipt
    after = store.links_for(source, direction="out")
    assert len(after) == 1
    assert (after[0].dst_ref_id, after[0].dst_ord) == (target, 0)
    assert after[0].id == before[0].id
    assert (
        "1 edge removed"
        in handler.link(
            id=source, target=endpoint, rel="related-to", mode="remove"
        ).body
    )
    assert store.links_for(source, direction="out") == []


@pytest.mark.parametrize("dry_run", [False, True])
def test_card_chunk_hint_names_the_card_handle(
    handler: MemoryHandler, store: Store, dry_run: bool
) -> None:
    """A card pin's kept edge is named by its pc handle, not paper:N~-1."""
    target = store.insert_ref(kind="paper", slug="example2026", title="Card fixture")
    card_id = store.chunks.upsert_card_combined(target.id, "Synthetic card fixture")
    handle = f"pc{card_id}"
    original = f"Evidence [{handle}]"
    source = _memory(handler, original)
    before = store.links_for(source, direction="out")
    assert len(before) == 1
    assert (before[0].dst_ref_id, before[0].dst_ord, before[0].dst_chunk_id) == (
        target.id,
        -1,
        card_id,
    )

    receipt = handler.edit(
        id=source,
        mode="find-replace",
        find=f"[{handle}]",
        text="condensed",
        dry_run=dry_run,
    ).body

    assert _hint(source, handle, dry_run=dry_run) in receipt
    assert "example2026~-1" not in receipt
    assert store.links_for(source, direction="out") == before
    if dry_run:
        assert _body(handler, store, source) == original
    else:
        assert _body(handler, store, source) == "Evidence condensed"


@pytest.mark.parametrize("dry_run", [False, True])
def test_invalid_chunk_stops_additions_and_the_kept_edge_is_hinted(
    handler: MemoryHandler, store: Store, dry_run: bool
) -> None:
    old = _memory(handler, "Previous evidence")
    invalid = _memory(handler, "This source has no requested chunk")
    valid = _memory(handler, "A later valid source")
    original = f"Evidence memory:{old}"
    replacement = f"memory:{invalid}~99999 memory:{valid}"
    source = _memory(handler, original)
    before = store.links_for(source, direction="out")

    receipt = handler.edit(
        id=source,
        mode="find-replace",
        find=f"memory:{old}",
        text=replacement,
        dry_run=dry_run,
    ).body

    assert _hint(source, f"me{old}", dry_run=dry_run) in receipt
    assert "- would add " not in receipt
    assert "- added " not in receipt
    if dry_run:
        assert "Mention sync would stop:" in receipt
        assert store.links_for(source, direction="out") == before
        assert _body(handler, store, source) == original
    else:
        assert {
            link.dst_ref_id for link in store.links_for(source, direction="out")
        } == {old}
        assert _body(handler, store, source) == f"Evidence {replacement}"


def test_preview_reports_unminted_part_without_write_calls(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _memory(handler, "Existing account")
    before_chunks = store.chunks.list_chunks_for_ref(source)
    writes: list[str] = []

    def reject_write(*_args: Any, **_kwargs: Any) -> None:
        writes.append("unexpected write")
        raise AssertionError("Mention preview must not mint parts or write")

    monkeypatch.setattr(store, "part_ref_id", lambda _lcsc: None)
    monkeypatch.setattr(store, "ensure_part_ref", reject_write)
    monkeypatch.setattr(store, "add_link", reject_write)
    monkeypatch.setattr(store, "remove_link", reject_write)
    monkeypatch.setattr(store, "update_ref", reject_write)
    monkeypatch.setattr(store.chunks, "replace_body_chunk", reject_write)

    receipt = handler.edit(
        id=source, mode="append", text="Additional evidence part:C12345", dry_run=True
    ).body

    assert (
        "Mention preview: part:C12345 has no live ref; apply may mint "
        "it and add a generated related-to edge."
    ) in receipt
    assert "Links:" not in receipt
    assert not writes
    assert not store.links_for(source, direction="out")
    assert store.chunks.list_chunks_for_ref(source) == before_chunks
    assert _body(handler, store, source) == "Existing account"


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("keep_mention", [False, True])
def test_retired_target_hint_requires_removing_the_mention(
    handler: MemoryHandler, store: Store, dry_run: bool, keep_mention: bool
) -> None:
    """Retirement leaves the edge intact and the hint tracks the prose."""
    target = _memory(handler, "Former evidence")
    original = f"Earlier account memory:{target}"
    source = _memory(handler, original)
    store.retire_ref(target)
    before = store.links_for(source, direction="out")
    assert len(before) == 1

    receipt = handler.edit(
        id=source,
        mode="find-replace",
        find="Earlier" if keep_mention else f" memory:{target}",
        text="Revised" if keep_mention else "",
        dry_run=dry_run,
    ).body

    assert (
        _hint(source, f"me{target}", dry_run=dry_run) in receipt
    ) is not keep_mention
    assert "Links:" not in receipt
    assert store.links_for(source, direction="out") == before
    if dry_run:
        assert _body(handler, store, source) == original
    elif keep_mention:
        assert _body(handler, store, source) == original.replace("Earlier", "Revised")
    else:
        assert _body(handler, store, source) == "Earlier account"


@pytest.mark.parametrize("dry_run", [False, True])
def test_later_unrelated_edit_does_not_repeat_the_hint(
    handler: MemoryHandler, store: Store, dry_run: bool
) -> None:
    """The hint names a mention *this* edit removed (gr826807 review): an
    edge an earlier edit already kept is not re-reported by every later
    edit whose text still does not name it."""
    target = _memory(handler, "Old evidence")
    source = _memory(handler, f"Evidence memory:{target}")
    first = handler.edit(
        id=source, mode="find-replace", find=f"memory:{target}", text="condensed"
    ).body
    assert _hint(source, f"me{target}") in first

    receipt = handler.edit(
        id=source,
        mode="find-replace",
        find="condensed",
        text="summary",
        dry_run=dry_run,
    ).body

    assert "from a mention" not in receipt
    assert "Links:" not in receipt
    assert {link.dst_ref_id for link in store.links_for(source, direction="out")} == {
        target
    }
    if dry_run:
        assert _body(handler, store, source) == "Evidence condensed"
    else:
        assert _body(handler, store, source) == "Evidence summary"


@pytest.mark.parametrize("dry_run", [False, True])
def test_machine_writer_preview_matches_mention_admission_refusal(
    handler: MemoryHandler, store: Store, dry_run: bool
) -> None:
    old = _memory(handler, "Original evidence")
    new = _memory(handler, "Proposed evidence")
    source = _memory(handler, f"Evidence memory:{old}")
    before = store.links_for(source, direction="out")

    with revision_context(
        "memory receipt test",
        model="test-model",
        trust_origin="generated",
        trust_actor_type="agent",
    ):
        receipt = handler.edit(
            id=source,
            mode="find-replace",
            find=f"memory:{old}",
            text=f"memory:{new}",
            dry_run=dry_run,
        ).body

    assert _hint(source, f"me{old}", dry_run=dry_run) in receipt
    assert "- would add " not in receipt
    assert "- added " not in receipt
    if dry_run:
        assert "Mention sync would stop: machine-edge-human-only" in receipt
        assert store.links_for(source, direction="out") == before
    else:
        assert {
            link.dst_ref_id for link in store.links_for(source, direction="out")
        } == {old}


def test_tilde_slug_hint_names_the_handle(handler: MemoryHandler, store: Store) -> None:
    """A slug carrying ``~`` is named by its handle, never re-parsed."""
    target = store.insert_ref(kind="paper", slug="source~notes", title="Tilde fixture")
    handle = f"pa{target.id}"
    source = _memory(handler, f"Evidence [{handle}]")

    receipt = handler.edit(
        id=source, mode="find-replace", find=f"[{handle}]", text="condensed"
    ).body

    assert f"removed: {handle}. " in receipt
    assert "source~notes" not in receipt


# ---------------------------------------------------------------------------
# Unresolved handle mentions (gr570723) — the write-time never-existed case
# the gardener's dangling_mention detector only sees once a handle is retired.
# ---------------------------------------------------------------------------

#: No ref in a test store gets anywhere near this id.
_DEAD_HANDLE = "me99999999"


def test_put_ack_names_unresolved_bracket_handle(
    handler: MemoryHandler, store: Store
) -> None:
    receipt = handler.put(
        text=f"Evidence ties the network to [{_DEAD_HANDLE}], not the hardware.",
        title="Unresolved mention fixture",
    ).body

    assert (
        f"Mention [{_DEAD_HANDLE}] does not resolve to a live ref; no "
        "mention edge was created for it."
    ) in receipt
    source = id_of(receipt)
    assert not store.links_for(source, direction="out")


@pytest.mark.parametrize("dry_run", [False, True])
def test_edit_receipt_names_unresolved_bracket_handle(
    handler: MemoryHandler, store: Store, dry_run: bool
) -> None:
    source = _memory(handler, "Original account")

    receipt = handler.edit(
        id=source,
        mode="append",
        text=f" See [{_DEAD_HANDLE}].",
        dry_run=dry_run,
    ).body

    verb = "would be" if dry_run else "was"
    assert (
        f"Mention [{_DEAD_HANDLE}] does not resolve to a live ref; no "
        f"mention edge {verb} created for it."
    ) in receipt
    assert not store.links_for(source, direction="out")


def test_resolved_bracket_handle_stays_silent(
    handler: MemoryHandler, store: Store
) -> None:
    target = _memory(handler, "Live evidence")

    receipt = handler.put(
        text=f"Evidence [me{target}].", title="Live mention fixture"
    ).body

    assert "does not resolve" not in receipt
    source = id_of(receipt)
    assert {link.dst_ref_id for link in store.links_for(source, direction="out")} == {
        target
    }


def test_non_handle_brackets_stay_silent(handler: MemoryHandler) -> None:
    """``[ab12]`` matches the bracket shape but no registered code; the
    read side keeps it literal and the write side must not flag it."""

    receipt = handler.put(
        text="The [hardware] note and [ab12] stay literal.",
        title="Literal bracket fixture",
    ).body

    assert "does not resolve" not in receipt


def test_self_mention_is_not_flagged(handler: MemoryHandler, store: Store) -> None:
    source = _memory(handler, "Self account")

    receipt = handler.edit(id=source, mode="append", text=f" See [me{source}].").body

    assert "does not resolve" not in receipt
    assert not store.links_for(source, direction="out")


# ---------------------------------------------------------------------------
# Bare-prose handles (gr702966): a handle written without brackets is the
# same mention — it links at write, warns when dead, and still counts
# toward the retire guard.
# ---------------------------------------------------------------------------


def test_uppercase_bare_handle_links_and_blocks_retirement(
    handler: MemoryHandler, store: Store
) -> None:
    target = _memory(handler, "Live evidence")

    receipt = handler.put(
        text=f"Evidence ME{target} bare.", title="Bare mention fixture"
    ).body

    assert "does not resolve" not in receipt
    source = id_of(receipt)
    assert {link.dst_ref_id for link in store.links_for(source, direction="out")} == {
        target
    }

    with pytest.raises(BadInput, match="live mention") as exc:
        handler.delete(id=target)
    assert f"Evidence ME{target} bare." in str(exc.value)


def test_put_ack_names_unresolved_bare_handle(
    handler: MemoryHandler, store: Store
) -> None:
    receipt = handler.put(
        text=f"Evidence ties the network to {_DEAD_HANDLE.upper()}, not the hardware.",
        title="Unresolved bare mention fixture",
    ).body

    assert (
        f"Mention {_DEAD_HANDLE} written bare does not resolve to a live "
        "ref; no mention edge was created for it."
    ) in receipt
    source = id_of(receipt)
    assert not store.links_for(source, direction="out")


def test_bare_mention_edit_keeps_the_edge_with_a_hint(
    handler: MemoryHandler, store: Store
) -> None:
    """A bare mention edited out keeps its link (gr826807), exactly like
    the bracketed form — the receipt hints at the kept edge."""
    target = _memory(handler, "Old evidence")
    source = _memory(handler, f"Evidence me{target} bare.")
    assert {link.dst_ref_id for link in store.links_for(source, direction="out")} == {
        target
    }

    receipt = handler.edit(
        id=source,
        mode="find-replace",
        find=f"me{target} bare",
        text="condensed",
    ).body

    assert _hint(source, f"me{target}") in receipt
    assert {link.dst_ref_id for link in store.links_for(source, direction="out")} == {
        target
    }
