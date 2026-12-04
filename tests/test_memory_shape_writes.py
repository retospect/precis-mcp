"""Shape advice accompanies writes and owns only its derived audit flags."""

from __future__ import annotations

from typing import Any
from unittest.mock import Mock

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers import _memory_shape
from precis.handlers.memory import MemoryHandler
from precis.mcpd.calls import parse as parse_call
from precis.store import ActorSlug, Store, Tag
from tests.conftest import _active_dsn, id_of

_CLEAN_TITLE = "Memory writes retain their evidence"
_CLEAN_BODY = "The evidence stays on the source ref.\nSource: memory:1"
_BAG = (
    "- Locks serialize competing writes.\n"
    "- Caches expire after a request.\n"
    "- Citations preserve source identity.\n"
    "- Threads report remaining work."
)


@pytest.fixture
def handler(hub: Hub) -> MemoryHandler:
    return MemoryHandler(hub=hub)


def _tags(store: Store, ref_id: int) -> set[str]:
    return {str(tag) for tag in store.tags_for(ref_id)}


@pytest.mark.parametrize(
    ("code", "title", "body", "tags", "fix"),
    [
        ("grab-bag", _CLEAN_TITLE, _BAG, [], "split into one claim"),
        (
            "unanchored-plan",
            _CLEAN_TITLE,
            "Slice 15 needs a write audit.",
            [],
            "add the owning",
        ),
        (
            "old-sha",
            _CLEAN_TITLE,
            "The evidence points at abcdef1234.",
            [],
            "replace with a live anchor",
        ),
        (
            "history-density",
            _CLEAN_TITLE,
            "The change landed.\nThe patch shipped.\n"
            "Evidence stays on the source ref.\nThe source has a stable handle.",
            [],
            "move still-true claims",
        ),
        (
            "missing-route",
            _CLEAN_TITLE,
            "Memory writes always retain evidence.",
            ["section:reference"],
            "add a cites/derived-from",
        ),
        (
            "title-shape",
            "docs/memory.md",
            _CLEAN_BODY,
            [],
            "state one claim",
        ),
        (
            "notation",
            _CLEAN_TITLE,
            "The cell is 3 cm^2 wide.",
            [],
            "precis-notation-canon",
        ),
    ],
)
def test_shape_write_advises_then_clean_rewrite_clears(
    handler: MemoryHandler,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    title: str,
    body: str,
    tags: list[str],
    fix: str,
) -> None:
    monkeypatch.setenv("PRECIS_MEMORY_ATTRIBUTION_GATE", "reject")
    monkeypatch.setattr(
        _memory_shape, "_commit_times", lambda shas: tuple((sha, 0) for sha in shas)
    )
    ack = handler.put(title=title, text=body, tags=tags)
    ref_id = id_of(ack.body)
    assert f"AUDIT:{code}:" in ack.body
    assert fix in ack.body
    assert f"AUDIT:{code}" in _tags(store, ref_id)
    assert handler._body_text(handler._resolve_live_ref(ref_id)) == body

    cleaned = handler.edit(
        id=ref_id, mode="replace", title=_CLEAN_TITLE, text=_CLEAN_BODY
    )
    assert f"AUDIT:{code}:" not in cleaned.body
    assert not any(tag.startswith("AUDIT:") for tag in _tags(store, ref_id))


@pytest.mark.parametrize(
    "edit",
    [
        {"mode": "replace", "text": "Slice 15 needs a write audit."},
        {"find": "The evidence", "text": "Slice 15 evidence"},
        {
            "mode": "insert",
            "find": "The evidence",
            "text": "Slice 15: ",
            "where": "before",
        },
        {"mode": "append", "text": "Slice 15 needs a write audit."},
        {"ops": [{"find": "The evidence", "text": "Slice 15 evidence"}]},
        {"title": "Slice 15 needs a write audit"},
    ],
)
def test_each_edit_door_advises_and_tags(
    handler: MemoryHandler, store: Store, edit: dict[str, Any]
) -> None:
    ref_id = id_of(handler.put(title=_CLEAN_TITLE, text=_CLEAN_BODY).body)
    ack = handler.edit(id=ref_id, **edit)
    assert "AUDIT:unanchored-plan:" in ack.body
    assert "AUDIT:unanchored-plan" in _tags(store, ref_id)


def test_delete_span_checks_resulting_body(
    handler: MemoryHandler, store: Store
) -> None:
    ref_id = id_of(
        handler.put(title=_CLEAN_TITLE, text="Slice 15 me1 needs a write audit.").body
    )
    assert "AUDIT:unanchored-plan" not in _tags(store, ref_id)
    ack = handler.edit(id=ref_id, mode="delete", find="me1 ")
    assert "AUDIT:unanchored-plan:" in ack.body
    assert "AUDIT:unanchored-plan" in _tags(store, ref_id)


def test_shape_codes_coexist_with_attribution(
    handler: MemoryHandler, store: Store
) -> None:
    source = id_of(
        handler.put(title="Evidence has no figures", text="No figures.").body
    )
    body = f"- Slice 15 remains open.\n- The scale is 5 nm per memory:{source}."
    ack = handler.put(title="Two claims need evidence", text=body)
    tags = _tags(store, id_of(ack.body))
    assert {
        "AUDIT:grab-bag",
        "AUDIT:unanchored-plan",
        "AUDIT:ungrounded-number",
    } <= tags


def test_clean_rewrite_preserves_author_flags(
    handler: MemoryHandler, store: Store
) -> None:
    ref_id = id_of(handler.put(title=_CLEAN_TITLE, text=_CLEAN_BODY).body)
    handler.tag(id=ref_id, add=["AUDIT:grab-bag"])
    handler.edit(id=ref_id, mode="replace", text=_CLEAN_BODY)
    assert "AUDIT:grab-bag" in _tags(store, ref_id)


def test_matching_audit_preserves_author_ownership_before_clean_rewrite(
    handler: MemoryHandler, store: Store
) -> None:
    ref_id = id_of(handler.put(title=_CLEAN_TITLE, text=_CLEAN_BODY).body)
    handler.tag(id=ref_id, add=["AUDIT:grab-bag"])
    dirty = handler.edit(id=ref_id, mode="replace", text=_BAG)
    assert "AUDIT:grab-bag:" in dirty.body
    with store.tx() as conn:
        row = conn.execute(
            "SELECT rt.set_by FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
            "WHERE rt.ref_id = %s AND t.namespace = 'AUDIT' AND t.value = 'grab-bag'",
            (ref_id,),
        ).fetchone()
    assert row is not None
    assert row[0] == "agent"

    clean = handler.edit(id=ref_id, mode="replace", text=_CLEAN_BODY)
    assert "AUDIT:grab-bag:" not in clean.body
    assert "AUDIT:grab-bag" in _tags(store, ref_id)


@pytest.mark.parametrize("set_by", ["system", "dream"])
def test_non_agent_creation_skips_shape_audit(
    handler: MemoryHandler,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    set_by: ActorSlug,
) -> None:
    audit = Mock(side_effect=AssertionError("non-agent writes skip shape checks"))
    monkeypatch.setattr("precis.handlers.memory.audit_shape", audit)
    ack, ref_id = handler._create_with_id(
        text=_BAG,
        tags=[],
        link=None,
        put_meta={"title": "memory_snapshot"},
        set_by=set_by,
    )
    audit.assert_not_called()
    assert "AUDIT:" not in ack.body
    assert not any(tag.startswith("AUDIT:") for tag in _tags(store, ref_id))
    assert handler._body_text(handler._resolve_live_ref(ref_id)) == _BAG


def test_unavailable_check_preserves_flags(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref_id = id_of(handler.put(title=_CLEAN_TITLE, text="Slice 15 is open.").body)

    def unavailable(**_kwargs: Any) -> None:
        raise RuntimeError("shape check unavailable")

    monkeypatch.setattr("precis.handlers.memory.audit_shape", unavailable)
    ack = handler.edit(id=ref_id, mode="replace", text=_CLEAN_BODY)
    assert "replaced body" in ack.body
    assert "AUDIT:unanchored-plan" in _tags(store, ref_id)


def test_git_unavailable_preserves_old_sha_flag(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref_id = id_of(handler.put(title=_CLEAN_TITLE, text=_CLEAN_BODY).body)
    store.add_tag(ref_id, Tag.closed("AUDIT", "old-sha"), set_by="system")

    def unavailable(_shas: tuple[str, ...]) -> tuple[tuple[str, int], ...]:
        raise FileNotFoundError("git unavailable")

    monkeypatch.setattr(_memory_shape, "_commit_times", unavailable)
    handler.edit(id=ref_id, mode="replace", text="The evidence points at abcdef1234.")
    assert "AUDIT:old-sha" in _tags(store, ref_id)


def test_dry_runs_propose_titles_without_writing(
    handler: MemoryHandler, store: Store
) -> None:
    preview = handler.put(title=_CLEAN_TITLE, text=_BAG, dry_run=True)
    assert "AUDIT:grab-bag:" in preview.body
    assert "Proposed atomic titles:" in preview.body
    assert "Locks serialize competing writes" in preview.body
    ref_id = id_of(handler.put(title=_CLEAN_TITLE, text=_CLEAN_BODY).body)
    preview = handler.edit(id=ref_id, mode="append", text=_BAG, dry_run=True)
    assert "Proposed atomic titles:" in preview.body
    assert handler._body_text(handler._resolve_live_ref(ref_id)) == _CLEAN_BODY
    assert "AUDIT:grab-bag" not in _tags(store, ref_id)


def test_evidence_edge_clears_missing_route(
    handler: MemoryHandler, store: Store
) -> None:
    source = id_of(
        handler.put(title="Evidence has a stable handle", text="Evidence.").body
    )
    ref_id = id_of(
        handler.put(
            title=_CLEAN_TITLE,
            text="Memory writes always retain evidence.",
            tags=["section:reference"],
        ).body
    )
    assert "AUDIT:missing-route" in _tags(store, ref_id)
    store.add_link(src_ref_id=ref_id, dst_ref_id=source, relation="cites")
    handler.edit(
        id=ref_id, mode="replace", text="Memory writes always retain evidence."
    )
    assert "AUDIT:missing-route" not in _tags(store, ref_id)


def _unrouted_reference(handler: MemoryHandler) -> tuple[int, str]:
    source = id_of(
        handler.put(title="Evidence has a stable handle", text="Evidence.").body
    )
    ref_id = id_of(
        handler.put(
            title=_CLEAN_TITLE,
            text="Memory writes always retain evidence.",
            tags=["section:reference"],
        ).body
    )
    return ref_id, f"memory:{source}"


@pytest.mark.parametrize("rel", ["cites", "derived-from"])
def test_route_link_reaudits_missing_route_without_a_body_write(
    handler: MemoryHandler, store: Store, rel: str
) -> None:
    """gr688899: the link door moves the flag; an unrelated rel does not."""
    ref_id, target = _unrouted_reference(handler)
    assert "AUDIT:missing-route" in _tags(store, ref_id)
    handler.link(id=ref_id, target=target, rel="related-to")
    assert "AUDIT:missing-route" in _tags(store, ref_id)
    handler.link(id=ref_id, target=target, rel=rel)
    assert "AUDIT:missing-route" not in _tags(store, ref_id)
    handler.link(id=ref_id, target=target, mode="remove", rel="related-to")
    assert "AUDIT:missing-route" not in _tags(store, ref_id)
    handler.link(id=ref_id, target=target, mode="remove", rel=rel)
    assert "AUDIT:missing-route" in _tags(store, ref_id)


def test_route_link_reaudit_covers_batch_passive_and_bare_remove(
    handler: MemoryHandler, store: Store
) -> None:
    ref_id, target = _unrouted_reference(handler)
    handler.link(id=[ref_id], target=target, rel="cites")
    assert "AUDIT:missing-route" not in _tags(store, ref_id)
    handler.link(id=ref_id, target=target, mode="remove")
    assert "AUDIT:missing-route" in _tags(store, ref_id)
    # ``cited-by`` from the evidence side stores the same ``cites`` row.
    handler.link(id=target.split(":")[1], target=f"memory:{ref_id}", rel="cited-by")
    assert "AUDIT:missing-route" not in _tags(store, ref_id)


def test_route_link_reaudit_keeps_an_author_set_flag(
    handler: MemoryHandler, store: Store
) -> None:
    ref_id, target = _unrouted_reference(handler)
    store.add_tag(ref_id, Tag.closed("AUDIT", "missing-route"), set_by="agent")
    handler.link(id=ref_id, target=target, rel="cites")
    assert "AUDIT:missing-route" in _tags(store, ref_id)


# ── edit(mode='audit'): the re-audit door (gr688899 spec item 2) ──


def test_edit_audit_clears_a_stale_flag_without_a_body_write(
    handler: MemoryHandler, store: Store
) -> None:
    """A flag a route edge already resolved still clears — the door is for
    nodes tagged before the link-time re-audit existed, or routed through
    another kind's link door."""
    ref_id, target = _unrouted_reference(handler)
    handler.link(id=ref_id, target=target, rel="cites")
    assert "AUDIT:missing-route" not in _tags(store, ref_id)
    store.add_tag(ref_id, Tag.closed("AUDIT", "missing-route"), set_by="system")
    ack = handler.edit(id=ref_id, mode="audit")
    assert "cleared AUDIT:missing-route" in ack.body
    assert "AUDIT:missing-route" not in _tags(store, ref_id)
    assert handler._body_text(handler._resolve_live_ref(ref_id)) == (
        "Memory writes always retain evidence."
    )


def test_edit_audit_sets_flags_its_detectors_find(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every detector runs, not just missing-route: a node written while
    the shape audit was down gets its flag on the next audit pass."""
    monkeypatch.setattr("precis.handlers.memory.audit_shape", lambda **_kw: None)
    ref_id = id_of(
        handler.put(
            title=_CLEAN_TITLE,
            text="Memory writes always retain evidence.",
            tags=["section:reference"],
        ).body
    )
    monkeypatch.undo()
    assert "AUDIT:missing-route" not in _tags(store, ref_id)
    ack = handler.edit(id=ref_id, mode="audit")
    assert "set AUDIT:missing-route" in ack.body
    assert "AUDIT:missing-route:" in ack.body
    assert "AUDIT:missing-route" in _tags(store, ref_id)


def test_edit_audit_preserves_an_author_set_flag(
    handler: MemoryHandler, store: Store
) -> None:
    ref_id = id_of(handler.put(title=_CLEAN_TITLE, text=_CLEAN_BODY).body)
    handler.tag(id=ref_id, add=["AUDIT:grab-bag"])
    handler.edit(id=ref_id, mode="audit")
    assert "AUDIT:grab-bag" in _tags(store, ref_id)


def test_edit_audit_reports_an_unchanged_clean_node(
    handler: MemoryHandler, store: Store
) -> None:
    ref_id = id_of(handler.put(title=_CLEAN_TITLE, text=_CLEAN_BODY).body)
    ack = handler.edit(id=ref_id, mode="audit")
    assert "AUDIT flags unchanged" in ack.body
    assert not any(tag.startswith("AUDIT:") for tag in _tags(store, ref_id))


def test_edit_audit_dry_run_reports_without_writing(
    handler: MemoryHandler, store: Store
) -> None:
    ref_id, target = _unrouted_reference(handler)
    handler.link(id=ref_id, target=target, rel="cites")
    store.add_tag(ref_id, Tag.closed("AUDIT", "missing-route"), set_by="system")
    ack = handler.edit(id=ref_id, mode="audit", dry_run=True)
    assert "no tags changed" in ack.body
    assert "AUDIT:missing-route" in _tags(store, ref_id)


def test_edit_audit_sweeps_a_batch_in_one_call(
    handler: MemoryHandler, store: Store
) -> None:
    first, _ = _unrouted_reference(handler)
    second, _ = _unrouted_reference(handler)
    out = handler.edit(id=[first, second], mode="audit")
    assert "AUDIT flags unchanged" in out.body
    for ref_id in (first, second):
        assert "AUDIT:missing-route" in _tags(store, ref_id)


@pytest.mark.parametrize(
    "kw",
    [
        {"text": "a rewrite"},
        {"title": "A retitle"},
        {"meta": {"hook": "a hook"}},
        {"find": "evidence"},
    ],
)
def test_edit_audit_refuses_content_args(
    handler: MemoryHandler, store: Store, kw: dict[str, Any]
) -> None:
    ref_id = id_of(handler.put(title=_CLEAN_TITLE, text=_CLEAN_BODY).body)
    with pytest.raises(BadInput, match='"mode": "audit"'):
        handler.edit(id=ref_id, mode="audit", **kw)


def _unregistered_section_node(handler: MemoryHandler, store: Store) -> int:
    """A live node carrying a ``section:`` value its space never
    registered — stamped at the store layer, the state a renamed or
    dropped type leaves behind (``put``/``tag`` refuse it up front).

    The space registers by its root hub's body naming the type set, so
    the hub pair comes first and the offending tag is added directly:
    ``validate_stored_sections`` then refuses a content edit on the node
    while ``mode='audit'`` still runs (review td771291).
    """
    space = "SPACE:scratch"
    root = id_of(
        handler.put(
            title="Slice audit hub: threads and reference",
            text="This space registers section:threads and section:reference.",
            tags=[space, "section:index"],
        ).body
    )
    sub = id_of(
        handler.put(
            title="Slice audit threads hub: threads",
            text="Threads of this space live here.",
            tags=[space, "section:index"],
        ).body
    )
    store.add_link(src_ref_id=sub, dst_ref_id=root, relation="part-of")
    ref_id = id_of(
        handler.put(
            title=_CLEAN_TITLE,
            text="Memory writes always retain evidence.",
            tags=[space, "section:reference"],
        ).body
    )
    store.add_tag(ref_id, Tag.open("section:bogus"), set_by="agent")
    return ref_id


def test_edit_audit_runs_past_an_unregistered_stored_section(
    handler: MemoryHandler, store: Store
) -> None:
    """The stored-section guard gates body writes only: ``dry_run``
    reports and a plain audit applies on a node the guard would refuse
    (review td771291)."""
    ref_id = _unregistered_section_node(handler, store)
    assert "AUDIT:missing-route" in _tags(store, ref_id)
    source = id_of(
        handler.put(title="Evidence has a stable handle", text="Evidence.").body
    )
    store.add_link(src_ref_id=ref_id, dst_ref_id=source, relation="cites")
    preview = handler.edit(id=ref_id, mode="audit", dry_run=True)
    assert "no tags changed" in preview.body
    assert "AUDIT:missing-route" in _tags(store, ref_id)
    ack = handler.edit(id=ref_id, mode="audit")
    assert "cleared AUDIT:missing-route" in ack.body
    assert "AUDIT:missing-route" not in _tags(store, ref_id)


def test_edit_audit_batch_keeps_earlier_results_past_a_guarded_node(
    handler: MemoryHandler, store: Store
) -> None:
    """A later id's unregistered section can no longer roll the batch
    back — both audits land in the one transaction."""
    first, target = _unrouted_reference(handler)
    handler.link(id=first, target=target, rel="cites")
    store.add_tag(first, Tag.closed("AUDIT", "missing-route"), set_by="system")
    guarded = _unregistered_section_node(handler, store)
    out = handler.edit(id=[first, guarded], mode="audit")
    assert "cleared AUDIT:missing-route" in out.body
    assert "AUDIT:missing-route" not in _tags(store, first)
    assert "AUDIT:missing-route" in _tags(store, guarded)


@pytest.mark.parametrize(
    "kw",
    [
        {"mode": "replace", "text": _CLEAN_BODY},
        {"find": "evidence", "text": "grounds"},
        {"title": "The evidence keeps a stable handle"},
        {"mode": "delete", "find": "evidence"},
    ],
)
def test_content_edit_on_an_unregistered_section_still_refused(
    handler: MemoryHandler, store: Store, kw: dict[str, Any]
) -> None:
    ref_id = _unregistered_section_node(handler, store)
    with pytest.raises(BadInput, match="invalid section"):
        handler.edit(id=ref_id, **kw)


def test_audit_tagged_search_names_the_reaudit_door(
    handler: MemoryHandler, store: Store
) -> None:
    ref_id, _ = _unrouted_reference(handler)
    out = handler.search(tags=["AUDIT:missing-route"])
    assert str(ref_id) in out.body
    assert "Next:" in out.body
    assert '"mode": "audit"' in out.body
    unrelated = handler.search(tags=["section:reference"])
    assert '"mode": "audit"' not in unrelated.body


def test_edit_audit_applies_the_locked_recheck_not_the_preflight(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A route link committed between the preflight read and the flag
    write decides the outcome: the audit re-derives on the locked row
    and must not apply its stale snapshot over the link's own re-audit
    (review td771291)."""
    ref_id, target = _unrouted_reference(handler)
    assert "AUDIT:missing-route" in _tags(store, ref_id)
    write_retried = handler._write_retried

    def interleaved(ref: int, what: str, fn: Any) -> Any:
        if what == "audit":
            # The cites edge clears the flag through the link door's own
            # re-audit — committed before the audit's locked pass opens.
            handler.link(id=ref_id, target=target, rel="cites")
            assert "AUDIT:missing-route" not in _tags(store, ref_id)
        return write_retried(ref, what, fn)

    monkeypatch.setattr(handler, "_write_retried", interleaved)
    ack = handler.edit(id=ref_id, mode="audit")
    # The stale preflight saw no route edge: applying it would re-set
    # the flag the link just cleared.
    assert "set AUDIT:missing-route" not in ack.body
    assert "AUDIT:missing-route" not in _tags(store, ref_id)


def test_attribution_flag_never_claims_an_author_set_flag(
    handler: MemoryHandler, store: Store
) -> None:
    """A matching miss must not claim a hand-set AUDIT:ungrounded-number:
    the ``add_tag`` upsert would flip ``set_by`` to 'system', and the next
    clean audit would delete the author's flag (review td771291) — the
    same ownership read ``_apply_shape_tags`` does."""
    source = id_of(
        handler.put(title="Evidence has no figures", text="No figures.").body
    )
    ref_id = id_of(handler.put(title=_CLEAN_TITLE, text=_CLEAN_BODY).body)
    handler.tag(id=ref_id, add=["AUDIT:ungrounded-number"])
    # The detector agrees the flag belongs; its upsert keeps the author.
    handler.edit(
        id=ref_id,
        mode="replace",
        text=f"The scale is 5 nm per memory:{source}.",
    )
    with store.tx() as conn:
        row = conn.execute(
            "SELECT rt.set_by FROM ref_tags rt JOIN tags t "
            "ON t.tag_id = rt.tag_id WHERE rt.ref_id = %s "
            "AND t.namespace = 'AUDIT' AND t.value = 'ungrounded-number'",
            (ref_id,),
        ).fetchone()
    assert row is not None
    assert row[0] == "agent"
    # A clean body rewrite and a re-audit both leave the author's flag.
    handler.edit(id=ref_id, mode="replace", text=_CLEAN_BODY)
    handler.edit(id=ref_id, mode="audit")
    assert "AUDIT:ungrounded-number" in _tags(store, ref_id)


def test_edit_audit_batch_dry_run_carries_each_ids_findings(
    handler: MemoryHandler, store: Store
) -> None:
    """``id=[...], dry_run=True`` reports what each audit found — the
    per-id first line alone said "audited" and dropped the detector
    advisories (review td771291)."""
    first, _ = _unrouted_reference(handler)
    second = id_of(handler.put(title=_CLEAN_TITLE, text=_CLEAN_BODY).body)
    out = handler.edit(id=[first, second], mode="audit", dry_run=True)
    assert f"dry run — audited me{first}" in out.body
    assert f"dry run — audited me{second}" in out.body
    assert "AUDIT:missing-route:" in out.body
    assert "AUDIT:missing-route" in _tags(store, first)
    assert "AUDIT:missing-route" not in _tags(store, second)


def test_shape_tag_failure_rolls_back_only_the_savepoint(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_tag = store.add_tag

    def broken_shape_tag(ref_id: int, tag: Tag, **kwargs: Any) -> None:
        if tag.prefix == "AUDIT" and tag.value == "unanchored-plan":
            kwargs["conn"].execute("SELECT missing_memory_shape_column")
        else:
            add_tag(ref_id, tag, **kwargs)

    monkeypatch.setattr(store, "add_tag", broken_shape_tag)
    ack = handler.put(title=_CLEAN_TITLE, text="Slice 15 is open.")
    ref_id = id_of(ack.body)
    assert handler._body_text(handler._resolve_live_ref(ref_id)) == "Slice 15 is open."
    assert "AUDIT:unanchored-plan" not in _tags(store, ref_id)


@pytest.mark.parametrize(
    ("concurrent_edit", "code"),
    [
        ({"title": "docs/memory.md"}, "title-shape"),
        ({"meta": {"type": "reference"}}, "missing-route"),
    ],
)
def test_body_write_audits_title_and_meta_committed_after_preflight(
    handler: MemoryHandler,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    concurrent_edit: dict[str, Any],
    code: str,
) -> None:
    """A stale clean snapshot must not clear the other writer's audit flag."""
    body = "Memory writes always retain evidence."
    ref_id = id_of(handler.put(title=_CLEAN_TITLE, text=body).body)
    write_body = handler._write_body

    def interleaved(*args: Any, **kwargs: Any) -> str | None:
        handler.edit(id=ref_id, **concurrent_edit)
        assert f"AUDIT:{code}" in _tags(store, ref_id)
        return write_body(*args, **kwargs)

    monkeypatch.setattr(handler, "_write_body", interleaved)
    ack = handler.edit(id=ref_id, mode="replace", text=body)
    assert f"AUDIT:{code}:" in ack.body
    assert f"AUDIT:{code}" in _tags(store, ref_id)


def test_title_write_audits_body_committed_after_preflight(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref_id = id_of(handler.put(title=_CLEAN_TITLE, text=_CLEAN_BODY).body)
    write_retried = handler._write_retried

    def interleaved(ref: int, what: str, fn: Any) -> Any:
        if what == "meta edit":
            handler.edit(id=ref_id, mode="replace", text="Slice 15 remains open.")
            assert "AUDIT:unanchored-plan" in _tags(store, ref_id)
        return write_retried(ref, what, fn)

    monkeypatch.setattr(handler, "_write_retried", interleaved)
    ack = handler.edit(id=ref_id, title=_CLEAN_TITLE)
    assert "AUDIT:unanchored-plan:" in ack.body
    assert "AUDIT:unanchored-plan" in _tags(store, ref_id)


def test_locked_recheck_does_not_repeat_git_lookup(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref_id = id_of(handler.put(title=_CLEAN_TITLE, text=_CLEAN_BODY).body)
    calls: list[tuple[str, ...]] = []

    def lookup(shas: tuple[str, ...]) -> tuple[tuple[str, int], ...]:
        calls.append(shas)
        return tuple((sha, 0) for sha in shas)

    monkeypatch.setattr(_memory_shape, "_commit_times", lookup)
    ack = handler.edit(
        id=ref_id, mode="replace", text="The evidence points at abcdef1234."
    )
    assert len(calls) == 1
    assert "AUDIT:old-sha:" in ack.body
    assert "AUDIT:old-sha" in _tags(store, ref_id)


def test_changed_git_context_preserves_concurrent_old_sha_flag(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref_id = id_of(handler.put(title=_CLEAN_TITLE, text=_CLEAN_BODY).body)
    monkeypatch.setattr(
        _memory_shape, "_commit_times", lambda shas: tuple((sha, 0) for sha in shas)
    )
    write_body = handler._write_body

    def interleaved(*args: Any, **kwargs: Any) -> str | None:
        handler.edit(id=ref_id, title="The evidence uses abcdef1234")
        assert "AUDIT:old-sha" in _tags(store, ref_id)
        return write_body(*args, **kwargs)

    monkeypatch.setattr(handler, "_write_body", interleaved)
    handler.edit(id=ref_id, mode="replace", text=_CLEAN_BODY)
    assert "AUDIT:old-sha" in _tags(store, ref_id)


_GRIPE_ROUTE = 'create {"path": "gripe/put", "link": "skill:precis-notation-canon", "rel": "raises-concern-about"'


def test_notation_warning_names_every_spot_and_never_blocks(
    handler: MemoryHandler, store: Store
) -> None:
    body = "Area is 3 cm^2 here.\nThe hybrid is $sp^2$ carbon."
    ack = handler.put(title=_CLEAN_TITLE, text=body)
    ref_id = id_of(ack.body)
    assert "AUDIT:notation:" in ack.body
    assert "cm^2" in ack.body and "$sp^2$" in ack.body
    assert "caret-exponent" in ack.body and "tex-residue" in ack.body
    assert _GRIPE_ROUTE in ack.body
    assert "AUDIT:notation" in _tags(store, ref_id)
    assert handler._body_text(handler._resolve_live_ref(ref_id)) == body


def test_notation_warning_on_edit_and_title(
    handler: MemoryHandler, store: Store
) -> None:
    ref_id = id_of(handler.put(title=_CLEAN_TITLE, text=_CLEAN_BODY).body)
    ack = handler.edit(id=ref_id, mode="append", text="Mobility is 5 cm^2/Vs.")
    assert "AUDIT:notation:" in ack.body
    ack = handler.edit(id=ref_id, title="The sp^2 hybrid is planar")
    assert "AUDIT:notation:" in ack.body
    assert "AUDIT:notation" in _tags(store, ref_id)


def test_notation_tag_clears_with_only_verbatim_quoted_range_remaining(
    handler: MemoryHandler, store: Store
) -> None:
    ref_id = id_of(handler.put(title=_CLEAN_TITLE, text="The floor is 800-900°C.").body)
    assert "AUDIT:notation" in _tags(store, ref_id)
    body = 'The source names the "800-900°C\ngraphenic floor" pattern.'
    ack = handler.edit(id=ref_id, mode="replace", text=body)
    assert "AUDIT:notation" not in ack.body
    assert "AUDIT:notation" not in _tags(store, ref_id)
    assert handler._body_text(handler._resolve_live_ref(ref_id)) == body


@pytest.mark.parametrize(
    "body",
    [
        'The paper says "area is 3 cm^2" verbatim.',
        "> area is 3 cm^2, quoted\nThe rest is clean.",
        "The derivation:\n$$\nE = \\frac{a^2}{b}\n$$\nholds.",
        "Run `x^2 $HOME` here.\nSee src/precis/a_b.py and 2026-08-22.",
        "The cell is 3 cm² wide, about ≈1 Å, 4600 rows, ×3.",
        # gr674576: a skill-rev sha8 is an identifier, not e-notation.
        "The rev list was read from precis-relations (rev 6e521678).",
    ],
)
def test_notation_exempt_and_clean_text_gets_no_warning(
    handler: MemoryHandler, store: Store, body: str
) -> None:
    ack = handler.put(title=_CLEAN_TITLE, text=body)
    assert "AUDIT:notation" not in ack.body
    assert "AUDIT:notation" not in _tags(store, id_of(ack.body))


# ── review td771291 round 2 ──


def test_audit_search_next_line_parses_as_a_literal_call(
    handler: MemoryHandler, store: Store
) -> None:
    """The ``Next:`` example must parse as one call: ids are JSON
    literals, so a bare ``me123`` is rejected."""
    ref_id, _ = _unrouted_reference(handler)
    out = handler.search(tags=["AUDIT:missing-route"])
    line = next(ln for ln in out.body.splitlines() if '"mode": "audit"' in ln)
    call = line[line.index("create {") :].strip()
    tool, path, kwargs = parse_call(call)
    assert (tool, path) == ("create", "memory/edit")
    assert kwargs["mode"] == "audit"
    assert str(kwargs["id"]).endswith(str(ref_id))


def test_system_owned_only_tag_mutations_leave_an_author_row(
    handler: MemoryHandler, store: Store
) -> None:
    """Ownership is enforced in the mutation itself, so a hand-set flag
    written after an ownership read cannot be claimed or deleted."""
    ref_id = id_of(handler.put(title=_CLEAN_TITLE, text=_CLEAN_BODY).body)
    tag = Tag.closed("AUDIT", "missing-route")
    store.add_tag(ref_id, tag, set_by="agent")
    store.add_tag(ref_id, tag, set_by="system", system_owned_only=True)
    assert store.remove_tag(ref_id, tag, system_owned_only=True) is False
    assert "AUDIT:missing-route" in _tags(store, ref_id)
    assert store.remove_tag(ref_id, tag) is True
    store.add_tag(ref_id, tag, set_by="system", system_owned_only=True)
    store.add_tag(ref_id, tag, set_by="system", system_owned_only=True)
    assert store.remove_tag(ref_id, tag, system_owned_only=True) is True


def test_passive_route_link_through_another_kind_reaudits_the_memory(
    handler: MemoryHandler, store: Store, hub: Hub
) -> None:
    from precis.handlers.todo import TodoHandler

    hub.register_handler("memory", handler)
    ref_id, _ = _unrouted_reference(handler)
    todo = TodoHandler(hub=hub)
    todo_id = id_of(todo.put(title="Evidence todo", text="Evidence.").body)
    assert "AUDIT:missing-route" in _tags(store, ref_id)
    todo.link(id=todo_id, target=f"memory:{ref_id}", rel="cited-by")
    assert "AUDIT:missing-route" not in _tags(store, ref_id)
    todo.link(id=todo_id, target=f"memory:{ref_id}", mode="remove", rel="cited-by")
    assert "AUDIT:missing-route" in _tags(store, ref_id)


def test_route_link_through_apply_link_ops_reaudits_the_memory(
    handler: MemoryHandler, store: Store, hub: Hub
) -> None:
    """paper (and the cache kinds) write edges through ``apply_link_ops`` —
    the shared link door moves a memory's flag like the numeric door does:
    ``cited-by`` stores ``memory -cites-> paper`` (review td771291)."""
    from precis.handlers.paper import PaperHandler

    hub.register_handler("memory", handler)
    ref_id, _ = _unrouted_reference(handler)
    paper = PaperHandler(hub=hub)
    paper.hub = hub  # what _register_with stashes on a booted handler
    store.insert_ref(kind="paper", slug="routed2026", title="Routed")
    assert "AUDIT:missing-route" in _tags(store, ref_id)
    paper.link(id="routed2026", target=f"memory:{ref_id}", rel="cited-by")
    assert "AUDIT:missing-route" not in _tags(store, ref_id)
    paper.link(
        id="routed2026", target=f"memory:{ref_id}", mode="remove", rel="cited-by"
    )
    assert "AUDIT:missing-route" in _tags(store, ref_id)


def test_bare_remove_reaudits_only_the_moved_outgoing_end(
    handler: MemoryHandler, store: Store, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wildcard ``unlink`` deletes the caller's outgoing edges only, so
    the target memory's own route set cannot have moved — no re-audit
    fires for it (review td771291). The passive-rel door still re-derives,
    and only when a row actually left."""
    from precis.handlers.todo import TodoHandler

    hub.register_handler("memory", handler)
    calls: list[int] = []
    monkeypatch.setattr(handler, "reaudit_route", calls.append)
    ref_id, _ = _unrouted_reference(handler)
    todo = TodoHandler(hub=hub)
    todo_id = id_of(todo.put(title="Evidence todo", text="Evidence.").body)
    todo.link(id=todo_id, target=f"memory:{ref_id}", rel="related-to")
    assert calls == []
    todo.link(id=todo_id, target=f"memory:{ref_id}", mode="remove")
    assert calls == []  # only `todo -related-to-> memory` left the table
    todo.link(id=todo_id, target=f"memory:{ref_id}", mode="remove", rel="cited-by")
    assert calls == []  # nothing removed — no stored `me -cites-> todo` edge
    todo.link(id=todo_id, target=f"memory:{ref_id}", rel="cited-by")
    assert calls == [ref_id]
    todo.link(id=todo_id, target=f"memory:{ref_id}", mode="remove", rel="cited-by")
    assert calls == [ref_id, ref_id]


def test_reaction_passive_route_add_and_remove_reaudit_memory(
    handler: MemoryHandler, store: Store, hub: Hub
) -> None:
    from precis.handlers.rxn import RxnHandler

    hub.register_handler("memory", handler)
    ref_id, _ = _unrouted_reference(handler)
    reaction = RxnHandler(hub=hub)
    store.insert_ref(kind="rxn", slug="route-evidence", title="Route evidence")
    target = f"memory:{ref_id}"

    assert "AUDIT:missing-route" in _tags(store, ref_id)
    reaction.link(id="route-evidence", target=target, rel="cited-by")
    assert "AUDIT:missing-route" not in _tags(store, ref_id)
    reaction.link(id="route-evidence", target=target, mode="remove")
    assert "AUDIT:missing-route" not in _tags(store, ref_id)
    reaction.link(id="route-evidence", target=target, mode="remove", rel="cited-by")
    assert "AUDIT:missing-route" in _tags(store, ref_id)


def test_memory_bare_remove_reaudits_caller_only(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref_id, _ = _unrouted_reference(handler)
    target_id, _ = _unrouted_reference(handler)
    target = f"memory:{target_id}"
    handler.link(id=ref_id, target=target, rel="cites")
    calls: list[int] = []
    monkeypatch.setattr(handler, "_reaudit_route", calls.append)

    handler.link(id=ref_id, target=target, mode="remove")

    assert calls == [ref_id]


def test_edit_audit_citation_reads_join_the_locked_transaction(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The locked pass's citation reads reuse its connection (review
    td771291): a second checkout would deadlock a one-connection pool."""
    ref_id, _target = _unrouted_reference(handler)
    seen: list[bool] = []

    def _probe(st: Store, body: str, **_kw: Any) -> list[Any]:
        with st.pool.connection() as conn:
            seen.append(conn.info.transaction_status.name == "INTRANS")
        return []

    monkeypatch.setattr("precis.handlers.memory.ungrounded_cited_numbers", _probe)
    handler.edit(id=ref_id, mode="audit")
    assert seen
    assert seen[-1] is True


def test_edit_audit_flags_a_real_cited_number_on_a_one_connection_pool(
    store: Store,
) -> None:
    """The unstubbed citation detector runs inside the locked
    transaction (review td771291): its evidence reads join the pinned
    connection — a second checkout on a one-connection pool would
    wait out ``pool.timeout`` and fail open, dropping the flag."""
    from precis.embedder import MockEmbedder

    small = Store.connect(_active_dsn(), min_size=1, max_size=1)
    try:
        small.pool.timeout = 5
        hub = Hub(store=small, embedder=MockEmbedder(dim=small.embedding_dim()))
        small_handler = MemoryHandler(hub=hub)
        source = id_of(
            small_handler.put(title="Evidence has no figures", text="No figures.").body
        )
        ref_id = id_of(
            small_handler.put(
                title=_CLEAN_TITLE,
                text=f"The scale is 5 nm per memory:{source}.",
            ).body
        )
        assert "AUDIT:ungrounded-number" in _tags(small, ref_id)
        small.remove_tag(ref_id, Tag.closed("AUDIT", "ungrounded-number"))

        ack = small_handler.edit(id=ref_id, mode="audit")

        assert "set AUDIT:ungrounded-number" in ack.body
        assert "AUDIT:ungrounded-number" in _tags(small, ref_id)
    finally:
        small.close()
