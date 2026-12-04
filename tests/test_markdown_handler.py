"""Tests for MarkdownHandler — phase 6 file kind."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from precis.dispatch import Hub
from precis.embedder import MockEmbedder
from precis.errors import BadInput, NotFound, Unsupported
from precis.handlers.markdown import MarkdownHandler
from precis.runtime import PrecisRuntime
from precis.store import Store
from tests.hintcheck import assert_hints_round_trip


@pytest.fixture
def md_root(tmp_path: Path) -> Path:
    """Empty markdown root for tests."""
    return tmp_path


@pytest.fixture
def handler(hub: Hub, md_root: Path) -> MarkdownHandler:
    return MarkdownHandler(hub=hub, root=md_root)


@pytest.fixture
def runtime(store: Store, md_root: Path) -> PrecisRuntime:
    """Full-dispatch runtime (handle inference included) pointed at
    ``md_root`` — needed to round-trip trailer hints that advertise a
    universal ``md<id>`` handle: :class:`MarkdownHandler` itself
    resolves plain file slugs (``ensure_ingested``) plus — since
    gr661900 — same-kind record handles (``md<id>``) by ref_id; the
    richer handle -> slug rewrite (chunk handles, foreign kinds)
    still lives one layer up, in
    ``PrecisRuntime._maybe_infer_kind_from_handle``. Calling
    ``handler.get(id='mc5')`` directly (bypassing dispatch, like
    the plain ``handler`` fixture) still can't serve a chunk
    handle — it raises the handle-aware BadInput."""
    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.embedder import MockEmbedder

    embedder = MockEmbedder(dim=store.embedding_dim())
    return PrecisRuntime(
        config=PrecisConfig(),
        hub=boot(store=store, embedder=embedder, precis_root=str(md_root)),
    )


def _write(root: Path, rel: str, content: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


# ── construction ─────────────────────────────────────────────────────


def test_construction_fails_on_missing_root(store: Store, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="does not exist"):
        MarkdownHandler(hub=Hub(store=store), root=tmp_path / "no-such-dir")


def test_construction_fails_on_file_root(store: Store, tmp_path: Path) -> None:
    f = tmp_path / "f.md"
    f.write_text("hi", encoding="utf-8")
    with pytest.raises(ValueError, match="not a directory"):
        MarkdownHandler(hub=Hub(store=store), root=f)


# ── index view ───────────────────────────────────────────────────────


def test_empty_root_lists_no_files(handler: MarkdownHandler) -> None:
    out = handler.get()
    assert "no markdown files" in out.body


def test_index_lists_files(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "alpha.md", "# A")
    _write(md_root, "beta.md", "# B")
    _write(md_root, "notes/meeting.md", "# Meeting")
    out = handler.get()
    assert "3 markdown file(s)" in out.body
    assert "alpha" in out.body
    assert "beta" in out.body
    assert "notes--meeting" in out.body


def test_path_form_index(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "x.md", "# X")
    out = handler.get(id="/")
    assert "1 markdown file" in out.body


def test_multidot_stem_index_lists_full_slug(
    handler: MarkdownHandler, md_root: Path
) -> None:
    """gr311326: markdown's index draws its slug map from the shared
    :meth:`PlaintextHandler._list_file_slugs_on_disk` (which strips
    the extension via ``file_slug_from_path`` only once). A stem with
    an interior dot (``notes.v2.md``) must be listed in full and
    resolve, not silently truncated to a slug ``get`` then 404s on."""
    _write(md_root, "notes.v2.md", "# v2")
    out = handler.get()
    assert "notes-v2" in out.body
    handler.get(id="notes-v2")  # must not raise


# ── gr345271: shared walk-budget truncation marker ──────────────────


def test_index_truncated_listing_carries_marker(
    handler: MarkdownHandler, md_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Markdown's ``_render_index`` override draws from the same
    :meth:`PlaintextHandler._list_file_slugs_on_disk` as plaintext's,
    so a truncated walk must carry the same ``⚠`` marker here too —
    proving the two ``_render_index`` overrides can't drift apart."""
    _write(md_root, "alpha.md", "# A")
    _write(md_root, "beta.md", "# B")

    real_walk = handler._walk_files

    def fake_walk_files(*, budget_s: float | None = None):
        paths, _truncated = real_walk(budget_s=budget_s)
        return paths[:1], True

    monkeypatch.setattr(handler, "_walk_files", fake_walk_files)

    out = handler.get()
    assert "⚠" in out.body
    assert "truncated at 1 file(s)" in out.body
    assert 'search {"t": "markdown"' in out.body


# ── overview ─────────────────────────────────────────────────────────


def test_overview_renders_metadata(handler: MarkdownHandler, md_root: Path) -> None:
    _write(
        md_root,
        "foo.md",
        "# Foo Title\n\nIntro paragraph.\n\n## Sub\n\nMore.\n",
    )
    out = handler.get(id="foo")
    assert "foo" in out.body
    assert "Foo Title" in out.body  # used as title
    assert "blocks:" in out.body
    assert "path:" in out.body
    # The TOC preview should surface the headings.
    assert "Foo Title" in out.body
    assert "Sub" in out.body


def test_overview_for_missing_file_raises(handler: MarkdownHandler) -> None:
    with pytest.raises(NotFound, match="not found"):
        handler.get(id="nonexistent")


# ── block-by-slug navigation ─────────────────────────────────────────


def test_get_block_by_slug(handler: MarkdownHandler, md_root: Path) -> None:
    _write(
        md_root,
        "doc.md",
        "# Title\n\nThe quick brown fox jumps.\n\n## Section\n\nMore content.\n",
    )
    # Force ingest by getting overview first.
    handler.get(id="doc")
    # The first paragraph's slug is content-derived.
    out = handler.get(id="doc/toc")
    assert "Title" in out.body and "Section" in out.body

    # Heading slug is predictable.
    out = handler.get(id="doc~title")
    assert "Title" in out.body
    out = handler.get(id="doc~section")
    assert "Section" in out.body


def test_get_block_by_pos(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "doc.md", "# H\n\nP1.\n\nP2.\n")
    out = handler.get(id="doc~0")
    assert "# H" in out.body
    out = handler.get(id="doc~1")
    assert "P1" in out.body


def test_missing_block_raises(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "doc.md", "# H\n")
    with pytest.raises(NotFound, match="no block"):
        handler.get(id="doc~nonexistent")
    with pytest.raises(NotFound, match="no block"):
        handler.get(id="doc~99")


# ── views ─────────────────────────────────────────────────────────────


def test_toc_view(handler: MarkdownHandler, md_root: Path) -> None:
    _write(
        md_root,
        "doc.md",
        "# Top\n\nIntro.\n\n## A\n\nA body.\n\n## B\n\nB body.\n",
    )
    out = handler.get(id="doc/toc")
    assert "Top" in out.body
    assert "A" in out.body and "B" in out.body


def test_toc_drill_down_hints_use_markdown_kind_and_round_trip(
    runtime: PrecisRuntime, md_root: Path
) -> None:
    """The shared ``_paper_toc.render_toc`` used to hardcode
    ``kind='paper'`` in its drill-down trailer, so a markdown file's
    ``/toc`` advertised
    ``get(kind='paper', id='doc~3..6/toc')`` — BadInput, wrong kind AND
    an addressing form (absolute chunk range combined with ``view=``)
    the file kinds don't support at all. Every hint the multi-H1
    trailer advertises must now parse *and* execute against the real
    dispatcher (handle inference included)."""
    _write(
        md_root,
        "doc.md",
        "# Top\n\nIntro para one.\n\n"
        "# Middle\n\nMid body one.\n\nMid body two.\n\nMid body three.\n\n"
        "# Bottom\n\nBottom body.\n",
    )
    out = runtime.dispatch("get", {"kind": "markdown", "id": "doc/toc"})
    assert "Next:" in out
    assert '"path": "paper/' not in out
    assert '"path": "markdown/' in out

    def _dispatch(verb: str, kwargs: dict[str, object]) -> str:
        return runtime.dispatch(verb, kwargs)

    assert_hints_round_trip(out, _dispatch)


def test_overview_next_hints_round_trip(runtime: PrecisRuntime, md_root: Path) -> None:
    """The overview's ``search(..., scope=...)`` hint advertised a
    universal handle (``scope='md42'``), but markdown's search
    resolves ``scope=`` as
    the file slug (``ensure_ingested``) — a handle 404s. And the "read
    one block" hint was a bare ``~SLUG`` placeholder with no slug
    anywhere on the page (headings render as ``~<int ord>``). Both
    must now parse and, for the concrete ``get`` hint, execute."""
    _write(
        md_root,
        "doc.md",
        "# Title\n\nIntro paragraph.\n\n## Sub\n\nMore.\n",
    )
    out = runtime.dispatch("get", {"kind": "markdown", "id": "doc"})
    assert "Next:" in out
    assert '"scope": "doc"' in out
    assert '"scope": "md' not in out

    def _dispatch(verb: str, kwargs: dict[str, object]) -> str:
        return runtime.dispatch(verb, kwargs)

    hints = assert_hints_round_trip(out, _dispatch)
    # The "read one block" hint anchors on the real first-heading
    # position ("Title" is ~0) rather than an unresolvable ~SLUG.
    assert any('"id": "doc~0"' in h for h in hints)


def test_raw_view(handler: MarkdownHandler, md_root: Path) -> None:
    body = "# Title\n\nHello.\n"
    _write(md_root, "doc.md", body)
    out = handler.get(id="doc/raw")
    assert out.body == body


def test_unknown_view_raises(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "doc.md", "# H\n")
    # An unsupported view via the explicit ``view=`` kwarg is rejected.
    with pytest.raises(Unsupported):
        handler.get(id="doc", view="unknownview")
    # An extensionless slash-path whose tail isn't a real view is now treated
    # as a file path (``doc/unknownview`` -> slug ``doc--unknownview``), so it
    # raises NotFound (the file), not Unsupported (a bogus view).
    with pytest.raises(NotFound):
        handler.get(id="doc/unknownview")


def test_view_plus_block_selector_rejected(
    handler: MarkdownHandler, md_root: Path
) -> None:
    _write(md_root, "doc.md", "# H\n")
    with pytest.raises(BadInput, match="cannot combine"):
        handler.get(id="doc~h/toc")


# ── lazy re-ingest ───────────────────────────────────────────────────


def test_lazy_reingest_picks_up_changes(
    handler: MarkdownHandler, md_root: Path
) -> None:
    p = _write(md_root, "doc.md", "# Original\n\nOld content.\n")
    handler.get(id="doc")  # ingest
    # Wait so mtime_ns differs even on coarse-grained filesystems.
    time.sleep(0.01)
    p.write_text("# Updated\n\nNew content here.\n", encoding="utf-8")
    out = handler.get(id="doc")
    assert "Updated" in out.body
    # Old paragraph slug should be gone; new one present.
    out2 = handler.get(id="doc/raw")
    assert "Updated" in out2.body
    assert "Old content" not in out2.body


def test_unchanged_file_keeps_ref(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "doc.md", "# Stable\n\nContent.\n")
    out1 = handler.get(id="doc")
    ref1 = handler.store.get_ref(kind="markdown", id="doc")
    assert ref1 is not None
    out2 = handler.get(id="doc")
    ref2 = handler.store.get_ref(kind="markdown", id="doc")
    assert ref2 is not None
    assert ref1.id == ref2.id  # same ref, no churn
    assert out1.body == out2.body


def test_deleted_file_is_served_from_stored_blocks(
    handler: MarkdownHandler, md_root: Path
) -> None:
    """A file absent under this root doesn't prove deletion — prod
    refs are written by workers whose workspaces live on other hosts
    (gr659000). Reads serve the stored blocks and must not retire the
    ref; only an explicit ``delete()`` retires it.
    """
    p = _write(md_root, "ephemeral.md", "# X\n\nstored body text\n")
    handler.get(id="ephemeral")
    p.unlink()
    out = handler.get(id="ephemeral")
    assert "on disk:" in out.body
    raw = handler.get(id="ephemeral/raw")
    assert "stored body text" in raw.body
    assert handler.store.get_ref(kind="markdown", id="ephemeral") is not None
    # Explicit file-level delete still retires.
    handler.delete(id="ephemeral", confirm="delete-file-ephemeral")
    assert handler.store.get_ref(kind="markdown", id="ephemeral") is None


def test_ensure_ingested_default_still_retires_missing_file(
    handler: MarkdownHandler, md_root: Path
) -> None:
    """Reconcile sweeps keep the mirror semantic: a file gone from a
    root the caller owns retires its ref (``cli/mirror_links`` relies
    on this)."""
    p = _write(md_root, "ephemeral.md", "# X\n")
    handler.get(id="ephemeral")
    p.unlink()
    assert handler.ensure_ingested("ephemeral") is None
    assert handler.store.get_ref(kind="markdown", id="ephemeral") is None


# ── search ───────────────────────────────────────────────────────────


def test_search_blocks(handler: MarkdownHandler, md_root: Path) -> None:
    _write(
        md_root,
        "doc.md",
        "# Title\n\nThe quick brown fox jumps.\n\n## Sub\n\nUnique snowflake content.\n",
    )
    handler.get(id="doc")  # ingest
    out = handler.get(id="doc")  # ensure
    out = handler.search(q="snowflake")
    assert "snowflake" in out.body.lower()
    assert "1 block hit" in out.body or "block hit" in out.body


def test_search_no_match(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "doc.md", "# H\n\nHello.\n")
    handler.get(id="doc")
    out = handler.search(q="zzzfrobnicate")
    assert "no markdown blocks match" in out.body


def test_search_with_scope(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "a.md", "# A\n\nApple banana.\n")
    _write(md_root, "b.md", "# B\n\nApple cherry.\n")
    handler.get(id="a")
    handler.get(id="b")
    out = handler.search(q="banana", scope="a")
    assert "block hit" in out.body
    out_b = handler.search(q="banana", scope="b")
    assert "no markdown blocks match" in out_b.body


def test_search_requires_query(handler: MarkdownHandler) -> None:
    with pytest.raises(BadInput):
        handler.search()


# ── put: create ──────────────────────────────────────────────────────


def test_put_create(handler: MarkdownHandler, md_root: Path) -> None:
    out = handler.put(
        id="newfile",
        text="# New File\n\nFirst content.\n",
        mode="create",
    )
    assert "created markdown" in out.body
    assert (md_root / "newfile.md").exists()
    # Content preserved.
    out = handler.get(id="newfile/raw")
    assert "New File" in out.body


def test_put_create_rejects_existing(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "existing.md", "# X\n")
    with pytest.raises(BadInput, match="already exists"):
        handler.put(id="existing", text="# Y\n", mode="create")


# ── put: append ──────────────────────────────────────────────────────


def test_put_append(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "doc.md", "# Doc\n\nFirst para.\n")
    handler.edit(id="doc", text="Appended paragraph.", mode="append")
    raw = (md_root / "doc.md").read_text(encoding="utf-8")
    assert "First para." in raw
    assert "Appended paragraph." in raw
    # The block list should now have the new paragraph.
    handler.get(id="doc")  # re-fetch to confirm parse worked
    out = handler.search(q="Appended")
    assert "Appended" in out.body


def test_put_append_requires_text(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "doc.md", "# X\n")
    with pytest.raises(BadInput, match="requires text"):
        handler.edit(id="doc", mode="append")


# ── put: replace ─────────────────────────────────────────────────────


def test_put_replace_block(handler: MarkdownHandler, md_root: Path) -> None:
    _write(
        md_root,
        "doc.md",
        "# Title\n\nOriginal paragraph.\n\n## Sub\n\nKeep me.\n",
    )
    handler.get(id="doc")  # ingest first so we know the slug
    # Find the slug for the "Original paragraph" block.
    ref = handler.store.get_ref(kind="markdown", id="doc")
    assert ref is not None
    blocks = handler.store.chunks.list_chunks_for_ref(ref.id)
    para = next(b for b in blocks if b.text.startswith("Original"))

    handler.edit(
        id=f"doc~{para.slug}",
        text="Replacement paragraph.",
        mode="replace",
    )
    raw = (md_root / "doc.md").read_text(encoding="utf-8")
    assert "Replacement paragraph." in raw
    assert "Original paragraph." not in raw
    # Sibling content preserved.
    assert "Keep me." in raw
    assert "## Sub" in raw


def test_put_replace_requires_block_selector(
    handler: MarkdownHandler, md_root: Path
) -> None:
    _write(md_root, "doc.md", "# X\n\nA.\n")
    with pytest.raises(BadInput, match="block selector"):
        handler.edit(id="doc", text="new", mode="replace")


def test_put_replace_unknown_block(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "doc.md", "# X\n\nA.\n")
    handler.get(id="doc")
    with pytest.raises(NotFound, match="block.*not found"):
        handler.edit(id="doc~nope", text="x", mode="replace")


# ── put: delete ──────────────────────────────────────────────────────


def test_put_delete_block(handler: MarkdownHandler, md_root: Path) -> None:
    _write(
        md_root,
        "doc.md",
        "# Title\n\nDelete me.\n\nKeep me.\n",
    )
    handler.get(id="doc")
    ref = handler.store.get_ref(kind="markdown", id="doc")
    assert ref is not None
    blocks = handler.store.chunks.list_chunks_for_ref(ref.id)
    target = next(b for b in blocks if b.text.startswith("Delete"))

    handler.delete(id=f"doc~{target.slug}")
    raw = (md_root / "doc.md").read_text(encoding="utf-8")
    assert "Delete me." not in raw
    assert "Keep me." in raw


def test_put_delete_requires_selector(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "doc.md", "# X\n")
    with pytest.raises(BadInput, match="block selector"):
        handler.delete(id="doc")


# ── put: bad mode ────────────────────────────────────────────────────


def test_put_bad_mode(handler: MarkdownHandler) -> None:
    with pytest.raises(BadInput, match="mode= is required"):
        handler.put(id="doc", text="x")
    with pytest.raises(BadInput, match="mode= is required"):
        handler.put(id="doc", text="x", mode="bogus")


# ── path traversal defence ───────────────────────────────────────────


def test_invalid_slug_blocked(handler: MarkdownHandler) -> None:
    with pytest.raises(BadInput, match="path traversal"):
        handler.get(id="../etc/passwd")
    with pytest.raises(BadInput, match="invalid markdown slug"):
        handler.get(id="UPPERCASE")


# ── nested files ──────────────────────────────────────────────────────


def test_nested_dir_files(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "deep/nested/file.md", "# Deep\n\nContent.\n")
    out = handler.get(id="deep--nested--file")
    assert "Deep" in out.body


# ── put: edit (anchored) ──────────────────────────────────────────────


def test_put_edit_swaps_token_in_block(handler: MarkdownHandler, md_root: Path) -> None:
    """The motivating example from the spec: 'over <the> fence' → 'over a fence'."""
    _write(md_root, "doc.md", "# Title\n\nThe fox jumps over the fence.\n")
    handler.get(id="doc")
    ref = handler.store.get_ref(kind="markdown", id="doc")
    assert ref is not None
    blocks = handler.store.chunks.list_chunks_for_ref(ref.id)
    para = next(b for b in blocks if "fox" in b.text)

    handler.edit(
        id=f"doc~{para.slug}",
        mode="find-replace",
        find="the",
        before="over ",
        after=" fence",
        text="a",
    )
    raw = (md_root / "doc.md").read_text(encoding="utf-8")
    assert "over a fence." in raw
    # The first 'The' should be untouched.
    assert raw.startswith("# Title\n\nThe fox")


def test_put_edit_whole_file_no_selector(
    handler: MarkdownHandler, md_root: Path
) -> None:
    """No ~selector → search the whole file."""
    _write(md_root, "doc.md", "# Title\n\nFoo and bar and baz.\n")
    handler.edit(
        id="doc",
        mode="find-replace",
        find="bar",
        text="QUX",
    )
    raw = (md_root / "doc.md").read_text(encoding="utf-8")
    assert "Foo and QUX and baz." in raw


def test_put_edit_match_all_replaces_every_occurrence(
    handler: MarkdownHandler, md_root: Path
) -> None:
    _write(md_root, "doc.md", "# T\n\nx is x and x.\n")
    handler.edit(
        id="doc",
        mode="find-replace",
        find="x",
        text="Y",
        match="all",
    )
    raw = (md_root / "doc.md").read_text(encoding="utf-8")
    assert "Y is Y and Y." in raw


def test_put_edit_match_nth_picks_specified(
    handler: MarkdownHandler, md_root: Path
) -> None:
    """td48771 Phase 2: ``match='nth'`` at the handler level — the resolver
    behaviour (test_edit_resolve.py) round-tripped through a real file."""
    _write(md_root, "doc.md", "# T\n\nx is x and x.\n")
    handler.edit(
        id="doc",
        mode="find-replace",
        find="x",
        text="Y",
        match="nth",
        nth=2,
    )
    raw = (md_root / "doc.md").read_text(encoding="utf-8")
    assert "x is Y and x." in raw


def test_put_edit_match_nth_out_of_range_errors(
    handler: MarkdownHandler, md_root: Path
) -> None:
    _write(md_root, "doc.md", "# T\n\nx is x.\n")
    with pytest.raises(BadInput) as excinfo:
        handler.edit(
            id="doc",
            mode="find-replace",
            find="x",
            text="Y",
            match="nth",
            nth=5,
        )
    assert "nth=5" in str(excinfo.value)


def test_put_edit_ambiguous_match_unique_errors(
    handler: MarkdownHandler, md_root: Path
) -> None:
    _write(md_root, "doc.md", "# T\n\nfoo and foo.\n")
    with pytest.raises(BadInput) as excinfo:
        handler.edit(id="doc", mode="find-replace", find="foo", text="bar")
    msg = str(excinfo.value)
    assert "2 matches" in msg or "matches" in msg


def test_put_edit_not_found_carries_actionable_hint(
    handler: MarkdownHandler, md_root: Path
) -> None:
    _write(md_root, "doc.md", "# Title\n\nHello world.\n")
    with pytest.raises(BadInput) as excinfo:
        handler.edit(id="doc", mode="find-replace", find="goodbye", text="x")
    msg = str(excinfo.value)
    assert "not found" in msg
    # Region label should include the file slug.
    assert "doc" in msg


def test_put_edit_requires_find(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "doc.md", "# T\n\nA.\n")
    with pytest.raises(BadInput, match="requires find="):
        handler.edit(id="doc", mode="find-replace", text="x")


def test_put_edit_requires_text(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "doc.md", "# T\n\nA.\n")
    with pytest.raises(BadInput, match="requires text="):
        handler.edit(id="doc", mode="find-replace", find="A")


def test_put_edit_no_op_errors(handler: MarkdownHandler, md_root: Path) -> None:
    """Identical find=text=text is a no-op and should not silently succeed."""
    _write(md_root, "doc.md", "# T\n\nfoo bar.\n")
    with pytest.raises(BadInput, match="no change"):
        handler.edit(id="doc", mode="find-replace", find="foo", text="foo")


def test_put_edit_persists_via_reingest(
    handler: MarkdownHandler, md_root: Path
) -> None:
    """After mode='edit', the next get() must see the new text."""
    _write(md_root, "doc.md", "# Title\n\nDraft version.\n")
    handler.edit(id="doc", mode="find-replace", find="Draft", text="Final")
    out = handler.get(id="doc/raw")
    assert "Final version." in out.body
    assert "Draft" not in out.body


# ── put: insert (anchored) ────────────────────────────────────────────


def test_put_insert_after_anchor(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "doc.md", "Hello world.\n")
    handler.edit(
        id="doc",
        mode="insert",
        find="Hello",
        where="after",
        text=" cruel",
    )
    raw = (md_root / "doc.md").read_text(encoding="utf-8")
    assert "Hello cruel world." in raw


def test_put_insert_before_anchor(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "doc.md", "world.\n")
    handler.edit(
        id="doc",
        mode="insert",
        find="world",
        where="before",
        text="big ",
    )
    raw = (md_root / "doc.md").read_text(encoding="utf-8")
    assert "big world." in raw


def test_put_insert_requires_where(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "doc.md", "x\n")
    with pytest.raises(BadInput, match="requires where="):
        handler.edit(id="doc", mode="insert", find="x", text="y")


def test_put_edit_invalid_match_policy(handler: MarkdownHandler, md_root: Path) -> None:
    _write(md_root, "doc.md", "# T\n\nfoo.\n")
    with pytest.raises(BadInput, match="unknown match policy"):
        handler.edit(
            id="doc",
            mode="find-replace",
            find="foo",
            text="bar",
            match="bogus",
        )


# ── put: dry_run ──────────────────────────────────────────────────────


def test_put_edit_dry_run_does_not_write(
    handler: MarkdownHandler, md_root: Path
) -> None:
    """dry_run=True must NOT touch the file on disk."""
    initial = "# Title\n\nDraft version.\n"
    _write(md_root, "doc.md", initial)
    out = handler.edit(
        id="doc",
        mode="find-replace",
        find="Draft",
        text="Final",
        dry_run=True,
    )
    # File still has the original content.
    assert (md_root / "doc.md").read_text(encoding="utf-8") == initial
    # Response is the dry-run header + diff.
    assert "DRY RUN" in out.body
    assert "Draft" in out.body or "-Draft" in out.body
    assert "Final" in out.body or "+Final" in out.body


def test_put_edit_dry_run_diff_has_unified_headers(
    handler: MarkdownHandler, md_root: Path
) -> None:
    _write(md_root, "doc.md", "before\nfoo\nafter\n")
    out = handler.edit(
        id="doc",
        mode="find-replace",
        find="foo",
        text="bar",
        dry_run="diff",
    )
    # Standard difflib unified-diff headers.
    assert "--- a/doc" in out.body
    assert "+++ b/doc" in out.body
    assert "-foo" in out.body
    assert "+bar" in out.body


def test_put_edit_dry_run_full_shows_post_edit_lines(
    handler: MarkdownHandler, md_root: Path
) -> None:
    _write(md_root, "doc.md", "alpha\nbeta\nfoo\ndelta\nepsilon\n")
    out = handler.edit(
        id="doc",
        mode="find-replace",
        find="foo",
        text="REPLACED",
        dry_run="full",
    )
    assert "DRY RUN" in out.body
    # Full view shows the post-edit line marked with `> `.
    assert "REPLACED" in out.body
    assert "> " in out.body  # marker for edited lines
    # Should NOT contain the diff `--- a/` / `+++ b/` headers.
    assert "--- a/" not in out.body


def test_put_edit_dry_run_validates_errors_before_write(
    handler: MarkdownHandler, md_root: Path
) -> None:
    """Even in dry-run, ``find`` not present is still an error."""
    _write(md_root, "doc.md", "# T\n\nhello.\n")
    with pytest.raises(BadInput, match="not found"):
        handler.edit(
            id="doc",
            mode="find-replace",
            find="nonexistent",
            text="x",
            dry_run=True,
        )


def test_put_edit_dry_run_block_scoped(handler: MarkdownHandler, md_root: Path) -> None:
    """dry_run on a block-scoped edit: diff still shows the file-level
    line numbers, file untouched."""
    initial = "# Title\n\nFirst paragraph with fox.\n\n## Sub\n\nOther.\n"
    _write(md_root, "doc.md", initial)
    handler.get(id="doc")  # ingest first
    ref = handler.store.get_ref(kind="markdown", id="doc")
    assert ref is not None
    blocks = handler.store.chunks.list_chunks_for_ref(ref.id)
    para = next(b for b in blocks if "fox" in b.text)

    out = handler.edit(
        id=f"doc~{para.slug}",
        mode="find-replace",
        find="fox",
        text="cat",
        dry_run=True,
    )
    assert (md_root / "doc.md").read_text(encoding="utf-8") == initial
    assert "DRY RUN" in out.body
    assert "-First paragraph with fox" in out.body
    assert "+First paragraph with cat" in out.body


def test_put_insert_dry_run_does_not_write(
    handler: MarkdownHandler, md_root: Path
) -> None:
    initial = "Hello world.\n"
    _write(md_root, "doc.md", initial)
    out = handler.edit(
        id="doc",
        mode="insert",
        find="Hello",
        where="after",
        text=" cruel",
        dry_run=True,
    )
    assert (md_root / "doc.md").read_text(encoding="utf-8") == initial
    assert "DRY RUN" in out.body
    assert "+Hello cruel world." in out.body


def test_put_edit_dry_run_rejects_unknown_mode(
    handler: MarkdownHandler, md_root: Path
) -> None:
    _write(md_root, "doc.md", "x\n")
    with pytest.raises(BadInput, match="dry_run must be"):
        handler.edit(
            id="doc",
            mode="find-replace",
            find="x",
            text="y",
            dry_run="brief",
        )


# ── td48771 Phase 3: cascade invariant ─────────────────────────────────
#
# A body edit must never leave a stale chunk_embeddings/chunk_summaries
# row pointing at superseded text (CLAUDE.md "Don't mutate body chunks").
# For file kinds the re-ingest path (``insert_chunks(replace=True)``)
# DELETEs the ref's chunks and re-INSERTs fresh rows; the FK's
# ``ON DELETE CASCADE`` takes chunk_embeddings/chunk_summaries with it,
# and the new chunk starts with no embedding — the worker will refill it.


def test_put_edit_cascades_stale_embedding_away(
    handler: MarkdownHandler, md_root: Path
) -> None:
    """The ``hub`` fixture wires a MockEmbedder, so ingest embeds
    synchronously (test-harness convenience, not a worker pass) — that
    means the invariant to check post-edit isn't "no embedding yet" but
    "no stale/orphaned row survives the old chunk_id, and the new one is
    freshly derived from the new text, not a leaked copy of the old
    vector"."""
    _write(md_root, "doc.md", "# Title\n\nFirst paragraph with fox.\n")
    handler.get(id="doc")  # force ingest — embeds synchronously
    ref = handler.store.get_ref(kind="markdown", id="doc")
    assert ref is not None
    old_block = next(
        b for b in handler.store.chunks.list_chunks_for_ref(ref.id) if "fox" in b.text
    )
    with handler.store.pool.connection() as conn:
        old_vector = conn.execute(
            "SELECT vector FROM chunk_embeddings WHERE chunk_id = %s",
            (old_block.id,),
        ).fetchone()
    assert old_vector is not None  # sanity: ingest embedded it

    handler.edit(id="doc", mode="find-replace", find="fox", text="cat")

    with handler.store.pool.connection() as conn:
        # The old chunk row (and its embedding) is gone — cascade delete,
        # not a stale row left pointing at superseded text.
        assert (
            conn.execute(
                "SELECT 1 FROM chunks WHERE chunk_id = %s", (old_block.id,)
            ).fetchone()
            is None
        )
        assert (
            conn.execute(
                "SELECT 1 FROM chunk_embeddings WHERE chunk_id = %s",
                (old_block.id,),
            ).fetchone()
            is None
        )

    fresh_ref = handler.store.get_ref(kind="markdown", id="doc")
    assert fresh_ref is not None
    new_block = next(
        b
        for b in handler.store.chunks.list_chunks_for_ref(fresh_ref.id)
        if "cat" in b.text
    )
    assert new_block.id != old_block.id
    with handler.store.pool.connection() as conn:
        new_vector = conn.execute(
            "SELECT vector FROM chunk_embeddings WHERE chunk_id = %s",
            (new_block.id,),
        ).fetchone()
    assert new_vector is not None
    # Freshly derived from "cat", not the old "fox" vector.
    assert new_vector != old_vector


# ── ingest-time embed guard (gr311327) ─────────────────────────────────
#
# gr311327's ROOT CAUSE was TexHandler's ``/toc`` \input walker calling
# ``ensure_ingested`` many times synchronously with no embed guard —
# markdown's own ``/toc`` is single-file (no recursive include walk,
# confirmed: ``_render_toc`` only touches the already-ingested ``ref``
# it's handed), so the "N ensure_ingested calls in one request" defect
# class doesn't reproduce here. What markdown DOES share with tex is
# the underlying ingest primitive (``ensure_ingested`` ->
# ``to_chunk_inserts``) — this test pins that a failing embedder
# degrades a markdown ingest to unembedded chunks instead of raising,
# same as the tex-side fix in ``tests/test_tex_handler.py``.


class _RaisingBatchEmbedder(MockEmbedder):
    def embed(self, texts: list[str]) -> list[list[float]]:
        raise RuntimeError("remote embed endpoint down")

    def embed_one(self, text: str) -> list[float]:
        raise RuntimeError("remote embed endpoint down")


def test_ingest_survives_raising_embedder_with_unembedded_chunks(
    store: Store, md_root: Path
) -> None:
    handler = MarkdownHandler(
        hub=Hub(store=store, embedder=_RaisingBatchEmbedder()), root=md_root
    )
    out = handler.put(id="doc", text="# Title\n\nSome body text.\n", mode="create")
    assert "created markdown" in out.body

    ref = store.get_ref(kind="markdown", id="doc")
    assert ref is not None
    with store.pool.connection() as conn:
        for block in store.chunks.list_chunks_for_ref(ref.id):
            row = conn.execute(
                "SELECT 1 FROM chunk_embeddings WHERE chunk_id = %s",
                (block.id,),
            ).fetchone()
            assert row is None
