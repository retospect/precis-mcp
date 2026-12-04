"""Tests for PlaintextHandler — the .txt / .log sibling of markdown."""

from __future__ import annotations

from pathlib import Path

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput, NotFound, Unsupported
from precis.handlers import plaintext as plaintext_mod
from precis.handlers.plaintext import PlaintextHandler
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.utils.plaintext_parse import parse_plaintext
from tests.hintcheck import assert_hints_round_trip


@pytest.fixture
def pt_root(tmp_path: Path) -> Path:
    """Handler root is a subdirectory of ``tmp_path`` so symlink-escape
    tests can plant targets at ``tmp_path / 'outside'`` and prove they
    cannot be reached from inside the root."""
    root = tmp_path / "root"
    root.mkdir()
    return root


@pytest.fixture
def handler(hub: Hub, pt_root: Path) -> PlaintextHandler:
    return PlaintextHandler(hub=hub, root=pt_root)


def _write(root: Path, rel: str, content: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


# ── parser ────────────────────────────────────────────────────────────


def test_parser_splits_on_blank_lines() -> None:
    text = "alpha one\nalpha two\n\nbeta only\n\n\ngamma\n"
    blocks = parse_plaintext(text)
    assert len(blocks) == 3
    assert blocks[0].text == "alpha one\nalpha two"
    assert blocks[1].text == "beta only"
    assert blocks[2].text == "gamma"
    # Line ranges are 1-indexed inclusive.
    assert blocks[0].line_start == 1
    assert blocks[0].line_end == 2
    assert blocks[1].line_start == 4
    assert blocks[2].line_start == 7


def test_parser_empty_returns_empty_list() -> None:
    assert parse_plaintext("") == []
    assert parse_plaintext("\n\n\n") == []


def test_parser_slugs_are_stable() -> None:
    text = "# heading\n\nbody of the paragraph\n"
    a = parse_plaintext(text)
    b = parse_plaintext(text)
    assert [blk.slug for blk in a] == [blk.slug for blk in b]


def test_parser_slugs_distinguish_same_first_words() -> None:
    """Two paragraphs that start the same must get different slugs."""
    text = "the fox jumps over\n\nthe fox jumps again\n"
    blocks = parse_plaintext(text)
    assert blocks[0].slug != blocks[1].slug


# ── construction ─────────────────────────────────────────────────────


def test_construction_fails_on_missing_root(store: Store, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="does not exist"):
        PlaintextHandler(hub=Hub(store=store), root=tmp_path / "no-such-dir")


def test_construction_fails_on_file_root(store: Store, tmp_path: Path) -> None:
    f = tmp_path / "f.txt"
    f.write_text("hi", encoding="utf-8")
    with pytest.raises(ValueError, match="not a directory"):
        PlaintextHandler(hub=Hub(store=store), root=f)


# ── index ─────────────────────────────────────────────────────────────


def test_empty_root_lists_no_files(handler: PlaintextHandler) -> None:
    out = handler.get()
    assert "no plaintext files in workspace" in out.body


def test_ls_sentinels_route_to_index(handler: PlaintextHandler, pt_root: Path) -> None:
    """``id='.'`` / ``./`` / ``''`` all act as ``ls`` — the natural
    invocations agents reach for to list files. Pre-fix, ``id='.'``
    raised ``BadInput: invalid plaintext slug: '.'``.
    """
    _write(pt_root, "alpha.txt", "hello")
    for sentinel in (".", "./", "", "/"):
        out = handler.get(id=sentinel)
        assert "1 plaintext file(s)" in out.body, f"sentinel {sentinel!r} failed"
        assert "alpha" in out.body


def test_index_lists_txt_and_log(handler: PlaintextHandler, pt_root: Path) -> None:
    _write(pt_root, "alpha.txt", "hello")
    _write(pt_root, "server.log", "boot line")
    _write(pt_root, "notes/daily.txt", "standup")
    # Non-plaintext files must not leak into the listing.
    _write(pt_root, "notes/ignore.md", "# md")
    out = handler.get()
    assert "3 plaintext file(s)" in out.body
    assert "alpha" in out.body
    assert "server" in out.body
    assert "notes--daily" in out.body
    assert "ignore" not in out.body


# ── gr345271: unbounded listing walk on a huge PRECIS_ROOT ──────────
#
# ``_walk_files`` used to run one unbounded ``os.walk`` per
# ``get(kind='plaintext'|'markdown'|'tex')`` listing call. With
# PRECIS_ROOT bind-mounted over a huge host tree that's seconds per
# call. Mirrors dc785a20's boot-time file-count fix: a wall-clock
# budget (:data:`precis.utils.walk_budget.FILE_WALK_BUDGET_S`, shared
# with the boot preamble so the two never disagree), checked once per
# directory, with a truncation marker in the rendered listing instead
# of silent partial results.


def test_walk_files_under_budget_is_unchanged(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """Comfortably under budget: same ``(paths, truncated=False)``
    shape as before the fix, for an ordinary small tree."""
    _write(pt_root, "alpha.txt", "hello")
    _write(pt_root, "notes/daily.txt", "standup")
    paths, truncated = handler._walk_files()
    assert truncated is False
    assert {p.name for p in paths} == {"alpha.txt", "daily.txt"}


def test_walk_files_stops_at_injected_budget(
    handler: PlaintextHandler, pt_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fake monotonic clock makes the trip point deterministic:
    ``os.walk`` visits ``pt_root`` itself before its one subdirectory,
    so injecting a clock that reports "budget exhausted" exactly on
    the second directory check proves the walk stopped after the
    first — collecting ``one.txt`` but never reaching ``sub/two.txt``.
    """
    _write(pt_root, "one.txt", "x")
    _write(pt_root, "sub/two.txt", "x")

    # Call 1: deadline = 0.0 + budget. Call 2: root-dir check (still
    # under budget). Call 3: sub-dir check (budget exhausted).
    clock = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(plaintext_mod.time, "monotonic", lambda: next(clock))

    paths, truncated = handler._walk_files(budget_s=1.0)
    assert truncated is True
    assert [p.name for p in paths] == ["one.txt"]


def test_index_zero_budget_reports_unknown_not_empty(
    handler: PlaintextHandler, pt_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A zero budget trips before the walk reaches even the root
    directory's own files (the ``>=`` check, same as dc785a20's boot
    count) — the listing must say "budget hit", never claim the
    workspace is empty when it hasn't actually looked."""
    _write(pt_root, "alpha.txt", "hello")
    monkeypatch.setattr(plaintext_mod, "FILE_WALK_BUDGET_S", 0.0)

    out = handler.get()
    assert "walk budget" in out.body
    assert "no plaintext files in workspace" not in out.body


def test_index_truncated_listing_carries_marker(
    handler: PlaintextHandler, pt_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once some files are collected before the budget trips, the
    rendered index carries a ``⚠`` truncation marker naming the count
    and the budget, alongside whatever partial listing it did manage."""
    _write(pt_root, "one.txt", "x")
    _write(pt_root, "sub/two.txt", "x")

    real_walk = handler._walk_files

    def fake_walk_files(*, budget_s: float | None = None) -> tuple[list, bool]:
        paths, _truncated = real_walk(budget_s=budget_s)
        return paths[:1], True

    monkeypatch.setattr(handler, "_walk_files", fake_walk_files)

    out = handler.get()
    assert "⚠" in out.body
    assert "truncated at 1 file(s)" in out.body
    assert "walk budget" in out.body
    assert 'search {"t": "plaintext"' in out.body


# ── overview + block reads ───────────────────────────────────────────


def test_overview_renders_metadata(handler: PlaintextHandler, pt_root: Path) -> None:
    _write(
        pt_root,
        "foo.txt",
        "First paragraph line one.\nFirst paragraph line two.\n\n"
        "Second paragraph here.\n",
    )
    out = handler.get(id="foo")
    assert "foo" in out.body
    assert "paragraphs:  2" in out.body
    assert "path:" in out.body


def test_overview_hints_round_trip_and_scope_is_a_slug(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """hint-audit item 2: the overview's ``Next:`` trailer must
    advertise ``scope='<file-slug>'`` (not a handle — this kind
    resolves search scope via ``ensure_ingested``, a path/cite_key
    lookup that 404s on a handle) and interpolate a REAL block slug
    for the ``~SLUG`` placeholder (the overview body just printed one)."""
    _write(
        pt_root,
        "foo.txt",
        "First paragraph line one.\nFirst paragraph line two.\n\n"
        "Second paragraph here.\n",
    )
    out = handler.get(id="foo")
    assert "~SLUG" not in out.body

    def dispatch(verb: str, kwargs: dict) -> object:
        kwargs.pop("kind", None)
        return getattr(handler, verb)(**kwargs)

    hints = assert_hints_round_trip(out.body, dispatch)
    scope_hint = next(h for h in hints if h.startswith("search "))
    assert '"scope": "foo"' in scope_hint
    # A handle form would 404 — prove the fixed hint form actually
    # dispatches (the round-trip helper above already executed it,
    # this re-asserts the specific regression it must not reintroduce).
    handler.search(q="paragraph", scope="foo")


def test_overview_for_missing_file_raises(handler: PlaintextHandler) -> None:
    with pytest.raises(NotFound, match="not found"):
        handler.get(id="nonexistent")


# ── gr659000: off-disk refs serve stored blocks, never retire on read ──
#
# Prod refs are written by workers whose workspaces live on other
# hosts; a read probe on a host where the file isn't mounted used to
# soft-retire the live ref and report NotFound. Reads now serve the
# stored blocks instead. Only explicit deletes and reconcile sweeps
# (``ensure_ingested`` default) retire on a missing file.


def test_get_serves_stored_blocks_for_off_disk_ref(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    p = _write(pt_root, "doc.txt", "alpha para\n\nbeta para\n")
    handler.get(id="doc")
    p.unlink()
    out = handler.get(id="doc")
    assert "on disk:" in out.body
    assert "alpha para" in out.body
    assert handler.store.get_ref(kind="plaintext", id="doc") is not None


def test_raw_reconstructs_body_from_stored_blocks(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    p = _write(pt_root, "doc.txt", "alpha para\n\nbeta para\n")
    handler.get(id="doc")
    p.unlink()
    out = handler.get(id="doc/raw")
    assert "reconstructed from 2 stored block(s)" in out.body
    assert "alpha para\n\nbeta para" in out.body


def test_block_get_and_search_scope_for_off_disk_ref(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    p = _write(pt_root, "doc.txt", "needle alpha\n\nhay beta\n")
    handler.get(id="doc")
    p.unlink()
    assert "needle alpha" in handler.get(id="doc~0").body
    out = handler.search(q="needle", scope="doc")
    assert "needle" in out.body
    assert handler.store.get_ref(kind="plaintext", id="doc") is not None


def test_edit_on_off_disk_ref_fails_without_retiring(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    p = _write(pt_root, "doc.txt", "alpha para\n")
    handler.get(id="doc")
    p.unlink()
    with pytest.raises(NotFound, match="not found on disk"):
        handler.edit(id="doc", mode="find-replace", find="alpha", text="gamma")
    assert handler.store.get_ref(kind="plaintext", id="doc") is not None


def test_ensure_ingested_default_still_retires_missing_file(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """Reconcile sweeps keep the mirror semantic: a file gone from a
    root the caller owns retires its ref (``cli/mirror_links`` relies
    on this)."""
    p = _write(pt_root, "doc.txt", "alpha para\n")
    handler.get(id="doc")
    p.unlink()
    assert handler.ensure_ingested("doc") is None
    assert handler.store.get_ref(kind="plaintext", id="doc") is None


# ── gr311326: suggester options= must all resolve ───────────────────
#
# ``file_slug_from_path`` strips the file's (one true) extension
# itself; ``_list_file_slugs_on_disk`` used to pre-strip via
# ``_strip_ext`` and hand the already-bare base to
# ``file_slug_from_path``, which then double-stripped any *further*
# '.' in the stem — the paper-ingest error-log naming convention
# (``<citekey>.error.log``) hits this exactly. The truncated slug was
# still listed/suggested, but could never resolve back.


def test_multidot_stem_slug_lists_full_and_round_trips(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    _write(pt_root, "errors/yang2023explainable.error.log", "boom")
    on_disk, _truncated = handler._list_file_slugs_on_disk()
    # Pre-fix this double-stripped to 'errors--yang2023explainable'
    # (the '.error' silently dropped), which then 404'd on get().
    assert "errors--yang2023explainable-error" in on_disk
    assert "errors--yang2023explainable" not in on_disk
    for slug in on_disk:
        handler.get(id=slug)  # must not raise — gr311326


def test_notfound_options_all_resolve_for_multidot_stem(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    _write(pt_root, "errors/yang2023explainable.error.log", "boom")
    with pytest.raises(NotFound) as excinfo:
        # A one-character typo close enough for the fuzzy-match
        # suggester to surface the real slug as an option.
        handler.get(id="errors--yang2023explainable-errer")
    options = excinfo.value.options or []
    assert options
    for slug in options:
        handler.get(id=slug)  # every suggested id must resolve, not 404 again


def test_ensure_ingested_falls_back_to_disk_scan_for_lossy_slug(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """``normalize()`` folds any char outside ``[a-z0-9_-]`` (a space,
    an interior '.', ...) to '-' — irreversibly. ``'my notes.txt'``
    encodes to slug ``'my-notes'``, but naively rebuilding
    ``'my-notes.txt'`` misses the real (space-named) file.
    ``ensure_ingested`` falls back to the same disk-scan map the
    suggester/index draw from, so the listed slug still resolves
    (gr311326)."""
    _write(pt_root, "my notes.txt", "hello there")
    out = handler.get(id="my-notes")
    assert "my-notes" in out.body


def test_lossy_slug_file_still_reports_on_disk(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """gr659000 review: the renderers' on-disk check must share
    ``ensure_ingested``'s lossy-slug fallback. ``'my notes.txt'`` is
    really on disk — its slug ``'my-notes'`` just doesn't
    string-rebuild to it — so the overview must not print the
    "on disk: no" marker and ``/raw`` must serve the file verbatim,
    not the stored-blocks reconstruction."""
    _write(pt_root, "my notes.txt", "hello there")
    out = handler.get(id="my-notes")
    assert "on disk:" not in out.body
    raw = handler.get(id="my-notes/raw")
    assert raw.body == "hello there"


def test_get_block_by_slug_and_pos(handler: PlaintextHandler, pt_root: Path) -> None:
    _write(pt_root, "doc.txt", "para one here.\n\npara two here.\n")
    # Force ingest via overview.
    handler.get(id="doc")
    out = handler.get(id="doc~0")
    assert "para one" in out.body
    out = handler.get(id="doc~1")
    assert "para two" in out.body


def test_missing_block_raises(handler: PlaintextHandler, pt_root: Path) -> None:
    _write(pt_root, "doc.txt", "single para.\n")
    with pytest.raises(NotFound, match="no paragraph"):
        handler.get(id="doc~nonexistent")
    with pytest.raises(NotFound, match="no paragraph"):
        handler.get(id="doc~99")


# ── view ──────────────────────────────────────────────────────────────


def test_raw_view(handler: PlaintextHandler, pt_root: Path) -> None:
    body = "line one\nline two\n\npara two.\n"
    _write(pt_root, "doc.txt", body)
    out = handler.get(id="doc/raw")
    assert out.body == body


def test_unsupported_view_rejected(handler: PlaintextHandler, pt_root: Path) -> None:
    _write(pt_root, "doc.txt", "hi.\n")
    # ``toc`` isn't a plaintext view; via the explicit view= kwarg it's rejected.
    with pytest.raises(Unsupported, match="unknown plaintext view"):
        handler.get(id="doc", view="toc")
    # As an extensionless slash-path, ``doc/toc`` is now a file path
    # (slug ``doc--toc``) → NotFound, not a bogus-view error.
    with pytest.raises(NotFound):
        handler.get(id="doc/toc")


# ── search ────────────────────────────────────────────────────────────


def test_search_requires_q(handler: PlaintextHandler) -> None:
    with pytest.raises(BadInput, match="search requires q"):
        handler.search()
    with pytest.raises(BadInput, match="search requires q"):
        handler.search(q="   ")


def test_search_empty_corpus_reports_nothing(handler: PlaintextHandler) -> None:
    out = handler.search(q="anything")
    assert "no plaintext blocks match" in out.body


def test_search_finds_lexical_match(handler: PlaintextHandler, pt_root: Path) -> None:
    _write(
        pt_root,
        "notes.txt",
        "Investigated the markdown gating issue.\n\n"
        "Wrapped up at 11am with no regressions.\n",
    )
    # Force ingest.
    handler.get(id="notes")
    out = handler.search(q="markdown gating")
    assert "markdown gating" in out.body.lower() or "notes" in out.body


# ── put: create / append / replace / delete ──────────────────────────


def test_put_create(handler: PlaintextHandler, pt_root: Path) -> None:
    out = handler.put(id="new-file", text="hello world.\n", mode="create")
    assert "created plaintext" in out.body
    assert (pt_root / "new-file.txt").exists()


def test_put_create_refuses_overwrite(handler: PlaintextHandler, pt_root: Path) -> None:
    _write(pt_root, "exists.txt", "already here.\n")
    with pytest.raises(BadInput, match="file already exists"):
        handler.put(id="exists", text="new", mode="create")


# ── gr311325: read-only PRECIS_ROOT mount surfaces a typed error ────


def test_put_create_on_readonly_mount_raises_unsupported(
    handler: PlaintextHandler, pt_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the write path hits EROFS (a ``:ro`` mount), ``put`` must
    raise a typed ``Unsupported`` — never the raw ``OSError`` that used
    to surface as ``[error:Internal] internal error in put: OSError``."""
    import errno

    from precis.handlers import plaintext as plaintext_mod

    def _erofs_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(plaintext_mod.tempfile, "mkstemp", _erofs_mkstemp)
    with pytest.raises(Unsupported, match="read-only") as exc_info:
        handler.put(id="new-file", text="hello world.\n", mode="create")
    assert "operator" in (exc_info.value.next or "") or "rw" in (
        exc_info.value.next or ""
    )
    # The failed write must not have landed a partial file.
    assert not (pt_root / "new-file.txt").exists()


def test_edit_on_readonly_mount_raises_unsupported(
    handler: PlaintextHandler, pt_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same translation on the ``edit`` verb (append writes through
    ``_atomic_write`` too)."""
    import errno

    from precis.handlers import plaintext as plaintext_mod

    _write(pt_root, "foo.txt", "original paragraph.\n")

    def _erofs_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(plaintext_mod.tempfile, "mkstemp", _erofs_mkstemp)
    with pytest.raises(Unsupported, match="read-only"):
        handler.edit(id="foo", text="new paragraph", mode="append")


def test_delete_file_on_readonly_mount_raises_unsupported(
    handler: PlaintextHandler,
    pt_root: Path,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whole-file delete goes through ``os.remove``, not
    ``_atomic_write`` — must translate too. The ref retire that now
    runs first must be rolled back as well: a refused delete changes
    nothing (gr660623/td661027)."""
    import errno

    _write(pt_root, "doc.txt", "x.\n")
    handler.get(id="doc")  # force ingest so the ref exists
    ref = store.get_ref(kind="plaintext", id="doc")
    assert ref is not None

    def _erofs_remove(*args: object, **kwargs: object) -> None:
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(plaintext_mod.os, "remove", _erofs_remove)
    with pytest.raises(Unsupported, match="read-only"):
        handler.delete(id="doc", confirm="delete-file-doc")
    assert (pt_root / "doc.txt").exists()
    live = store.get_ref(kind="plaintext", id="doc")
    assert live is not None and live.retired_at is None, (
        "the refused delete must roll its ref retire back"
    )


def test_put_create_non_readonly_oserror_still_raises_oserror(
    handler: PlaintextHandler, pt_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-EROFS ``OSError`` (disk full, etc.) is a real problem and
    must NOT be masked as "read-only" — it should still surface
    unchanged so it isn't silently misdiagnosed."""
    import errno

    from precis.handlers import plaintext as plaintext_mod

    def _enospc_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(plaintext_mod.tempfile, "mkstemp", _enospc_mkstemp)
    with pytest.raises(OSError, match="No space left"):
        handler.put(id="new-file", text="hello world.\n", mode="create")


def test_put_append(handler: PlaintextHandler, pt_root: Path) -> None:
    _write(pt_root, "foo.txt", "original paragraph.\n")
    out = handler.edit(id="foo", text="new paragraph", mode="append")
    # New unified write-result shape: names verb, block, line range,
    # and file slug so chained edits don't need a /toc round-trip
    # (MCP critic MAJOR-C 2026-05-02).
    assert out.body.startswith("appended chunk ")
    assert "'foo'" in out.body
    assert " (L" in out.body
    content = (pt_root / "foo.txt").read_text(encoding="utf-8")
    assert "original paragraph" in content
    assert "new paragraph" in content


def test_put_append_requires_text(handler: PlaintextHandler, pt_root: Path) -> None:
    _write(pt_root, "foo.txt", "x.\n")
    with pytest.raises(BadInput, match="append requires text"):
        handler.edit(id="foo", mode="append")


def test_put_replace_by_pos(handler: PlaintextHandler, pt_root: Path) -> None:
    _write(pt_root, "doc.txt", "first paragraph.\n\nsecond paragraph.\n")
    # Force ingest, then replace paragraph 0.
    handler.get(id="doc")
    out = handler.edit(id="doc~0", text="FIRST (edited) paragraph.", mode="replace")
    assert out.body.startswith("replaced chunk ")
    assert "'doc'" in out.body
    content = (pt_root / "doc.txt").read_text(encoding="utf-8")
    assert "FIRST (edited)" in content
    assert "second paragraph" in content


def test_put_delete_by_pos(handler: PlaintextHandler, pt_root: Path) -> None:
    _write(pt_root, "doc.txt", "keep me.\n\ndrop me.\n\nkeep me too.\n")
    handler.get(id="doc")  # force ingest
    out = handler.delete(id="doc~1")
    assert out.body.startswith("deleted chunk ")
    assert "'doc'" in out.body
    content = (pt_root / "doc.txt").read_text(encoding="utf-8")
    assert "keep me" in content
    assert "drop me" not in content


def test_put_delete_file_without_selector_rejected(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    _write(pt_root, "doc.txt", "x.\n")
    with pytest.raises(BadInput, match="requires a block selector"):
        handler.delete(id="doc")


# ── put: anchored edit + insert (shared protocol) ────────────────────


def test_put_edit_surgical(handler: PlaintextHandler, pt_root: Path) -> None:
    _write(
        pt_root,
        "log.txt",
        "Session opened at 09:15 with tests failing.\n\nResolved at 11:00.\n",
    )
    out = handler.edit(
        id="log",
        mode="find-replace",
        find="09:15",
        text="09:20",
    )
    assert out.body.startswith("edited chunk ")
    assert "'log'" in out.body
    assert " (L" in out.body
    content = (pt_root / "log.txt").read_text(encoding="utf-8")
    assert "09:20" in content
    assert "09:15" not in content


def test_put_edit_requires_find(handler: PlaintextHandler, pt_root: Path) -> None:
    _write(pt_root, "log.txt", "x.\n")
    with pytest.raises(BadInput, match="requires find") as exc:
        handler.edit(id="log", mode="find-replace", text="y")
    # Error echoes the user's wire-level mode name, not the internal
    # alias. See test_python_handler_writes::test_edit_requires_text
    # for the rationale.
    assert "find-replace" in str(exc.value)
    assert "mode='edit'" not in str(exc.value)


def test_put_edit_requires_text(handler: PlaintextHandler, pt_root: Path) -> None:
    _write(pt_root, "log.txt", "x.\n")
    with pytest.raises(BadInput, match="requires text=") as exc:
        handler.edit(id="log", mode="find-replace", find="x")
    assert "find-replace" in str(exc.value)
    assert "mode='edit'" not in str(exc.value)


def test_missing_text_error_leads_with_delete_idiom(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """MCP critic 2026-05-03: small-model retry loop regression.

    The previous error message buried ``text=''`` as a parenthetical,
    which a 7B caller couldn't see past. The replacement must lead
    with the two explicit options — DELETE vs REPLACE — so even a
    truncated render (the common sortie log line caps the body at
    ~200B) carries the actionable idiom.
    """
    _write(pt_root, "log.txt", "x.\n")
    with pytest.raises(BadInput) as exc:
        handler.edit(id="log", mode="find-replace", find="x")
    body = str(exc.value)
    # Delete idiom must appear in the first ~200B so truncation
    # preserves it.
    head = body[:200]
    assert "text=''" in head
    assert "DELETE" in head or "delete" in head


def test_missing_text_error_includes_full_recipe(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """The ``next:`` hint must be a copy-pasteable ``edit(...)`` call
    echoing every kwarg the caller supplied.

    Previous hint was ``"add text='...' to the call"`` — actionable
    in prose but impossible to copy-paste when the caller had already
    sent a 10-kwarg invocation. Small models retried byte-identical
    instead of reconstructing.
    """
    _write(pt_root, "log.txt", "hello world doi\n")
    with pytest.raises(BadInput) as exc:
        handler.edit(
            id="log",
            mode="find-replace",
            find="doi",
            before="hello ",
            after="",
            match="unique",
        )
    recipe = exc.value.next or ""
    # Recipe is a complete edit() call with every supplied kwarg
    # echoed verbatim.
    assert "edit(" in recipe
    assert "kind='plaintext'" in recipe
    assert "id='log'" in recipe
    assert "mode='find-replace'" in recipe
    assert "find='doi'" in recipe
    assert "before='hello '" in recipe
    assert "text=''" in recipe


def test_missing_find_error_includes_full_recipe(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """Symmetric to the text-missing case. Previous recipe was already
    fully-formed; this test pins it so the find branch doesn't regress
    while the text branch is refactored.
    """
    _write(pt_root, "log.txt", "x\n")
    with pytest.raises(BadInput) as exc:
        handler.edit(id="log", mode="find-replace", text="y")
    recipe = exc.value.next or ""
    assert "edit(" in recipe
    assert "kind='plaintext'" in recipe
    assert "id='log'" in recipe
    assert "mode='find-replace'" in recipe


def test_put_insert_before_anchor(handler: PlaintextHandler, pt_root: Path) -> None:
    _write(pt_root, "log.txt", "end of story.\n")
    out = handler.edit(
        id="log",
        mode="insert",
        find="end of story",
        where="before",
        text="PREFIX: ",
    )
    assert out.body.startswith("inserted chunk ")
    assert "'log'" in out.body
    assert "PREFIX: end of story" in (pt_root / "log.txt").read_text(encoding="utf-8")


def test_put_insert_after_anchor(handler: PlaintextHandler, pt_root: Path) -> None:
    """td48771 Phase 2: ``where='after'`` — only ``before`` was exercised
    at the handler level; the resolver-level coverage lives in
    test_edit_resolve.py."""
    _write(pt_root, "log.txt", "start of story.\n")
    out = handler.edit(
        id="log",
        mode="insert",
        find="start of",
        where="after",
        text=" the",
    )
    assert out.body.startswith("inserted chunk ")
    assert "start of the story" in (pt_root / "log.txt").read_text(encoding="utf-8")


def test_put_edit_match_all_replaces_every_occurrence(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    _write(pt_root, "doc.txt", "x is x and x.\n")
    handler.edit(id="doc", mode="find-replace", find="x", text="Y", match="all")
    assert "Y is Y and Y." in (pt_root / "doc.txt").read_text(encoding="utf-8")


def test_put_edit_match_nth_picks_specified(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    _write(pt_root, "doc.txt", "x is x and x.\n")
    handler.edit(id="doc", mode="find-replace", find="x", text="Y", match="nth", nth=2)
    assert "x is Y and x." in (pt_root / "doc.txt").read_text(encoding="utf-8")


def test_put_edit_ambiguous_match_unique_errors(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    _write(pt_root, "doc.txt", "foo and foo.\n")
    with pytest.raises(BadInput) as excinfo:
        handler.edit(id="doc", mode="find-replace", find="foo", text="bar")
    assert "matches" in str(excinfo.value)


def test_put_edit_not_found_carries_actionable_hint(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """``find`` is well-formed but absent from the file — distinct from
    the requires-find/requires-text cases already covered above."""
    _write(pt_root, "doc.txt", "hello world.\n")
    with pytest.raises(BadInput) as excinfo:
        handler.edit(id="doc", mode="find-replace", find="goodbye", text="x")
    msg = str(excinfo.value)
    assert "not found" in msg
    assert "doc" in msg


def test_edit_dry_run_diff(handler: PlaintextHandler, pt_root: Path) -> None:
    _write(pt_root, "doc.txt", "foo.\n")
    out = handler.edit(
        id="doc",
        mode="find-replace",
        find="foo",
        text="bar",
        dry_run=True,
    )
    # Dry-run must not touch disk.
    assert "foo" in (pt_root / "doc.txt").read_text(encoding="utf-8")
    # The body should be a unified diff.
    assert "---" in out.body or "+++" in out.body or "no diff" in out.body


# ── .log files share the kind ────────────────────────────────────────


def test_log_extension_is_supported(handler: PlaintextHandler, pt_root: Path) -> None:
    _write(pt_root, "server.log", "boot ok\n\nrequest 200\n")
    out = handler.get(id="server")
    assert "server" in out.body
    assert "paragraphs:  2" in out.body
    # Reading /raw returns the .log content verbatim.
    raw = handler.get(id="server/raw")
    assert "boot ok" in raw.body


def test_log_write_preserves_extension(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """Creating a file always lands as .txt, but editing an existing
    .log file must not rewrite it to .txt on the next write."""
    _write(pt_root, "server.log", "line one.\n")
    handler.get(id="server")  # ingest to pin the .log extension in meta
    handler.edit(id="server", text="line two.", mode="append")
    # Still a .log on disk.
    assert (pt_root / "server.log").exists()
    assert not (pt_root / "server.txt").exists()


# ── path traversal defense ───────────────────────────────────────────


def test_invalid_slug_rejected(handler: PlaintextHandler) -> None:
    with pytest.raises(BadInput, match="path traversal"):
        handler.get(id="../escape")
    with pytest.raises(BadInput, match="invalid plaintext slug"):
        handler.get(id="UPPERCASE")


def test_symlink_inside_root_targeting_outside_is_invisible(
    handler: PlaintextHandler, pt_root: Path, tmp_path: Path
) -> None:
    """A symlink **inside** ``self.root`` whose target lives **outside**
    must NOT be reachable. ``Path.resolve()`` follows the symlink, the
    resolved path then fails ``relative_to(self.root)``.

    This is the canonical write-access guarantee for ``PRECIS_ROOT``:
    "every path goes through ``resolve() + relative_to``" \u2014 if it
    regresses, this test trips first.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("SECRET DATA", encoding="utf-8")

    # Plant a symlink inside the root pointing at the outside file.
    link = pt_root / "leak.txt"
    link.symlink_to(secret)

    # The walker must NOT pick the link up (it resolves outside root,
    # so the index is empty).
    out = handler.get()
    assert "leak" not in out.body
    assert "0 plaintext file(s)" in out.body or "no plaintext files" in out.body

    # Direct slug resolution must refuse with BadInput, not return
    # the secret data.
    with pytest.raises(BadInput, match="path traversal not allowed"):
        handler.get(id="leak")


def test_symlinked_subdirectory_inside_root_is_walked(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """Sanity counterpart: a symlink that points to a subdirectory
    **inside** the root remains reachable. We're not banning symlinks,
    only escapes that leave the root."""
    real = pt_root / "real-subdir"
    real.mkdir()
    (real / "note.txt").write_text("inside content", encoding="utf-8")
    link = pt_root / "via-link"
    link.symlink_to(real)

    # Slug uses ``--`` separator for path components.
    out = handler.get(id="real-subdir--note")
    assert "inside content" in out.body or "real-subdir--note" in out.body


# ── PRECIS_ROOT is the LLM's universe (no absolute paths leaked) ─────


def test_index_does_not_leak_absolute_root_path(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """The agent sees the root as the abstract "workspace"; it must
    never see the absolute filesystem path of the configured root in
    any rendered output. The index is the loudest case (it always
    names the root)."""
    _write(pt_root, "log.txt", "a paragraph.\n")
    out = handler.get()
    assert str(pt_root) not in out.body
    # Neutral agent-facing terminology — never the ops env-var name.
    assert "PRECIS_ROOT" not in out.body
    assert "workspace" in out.body


def test_empty_index_does_not_leak_absolute_root_path(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """The empty-index branch has its own format string; covered
    separately."""
    out = handler.get()
    assert str(pt_root) not in out.body
    assert "PRECIS_ROOT" not in out.body
    assert "workspace" in out.body


def test_notfound_does_not_leak_absolute_root_path(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """Error messages were the original leak vector. Confirm the
    refactored messages stay agent-facing — neither the absolute path
    nor the ops env-var name."""
    with pytest.raises(NotFound) as exc:
        handler.get(id="ghost")
    msg = str(exc.value)
    assert str(pt_root) not in msg
    assert "PRECIS_ROOT" not in msg
    assert "workspace" in msg


def test_put_on_existing_does_not_leak_absolute_path(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """``put(mode='create')`` on an existing slug used to surface the
    absolute filesystem path of the existing file. Now it must show
    only the slug."""
    _write(pt_root, "exists.txt", "old content\n")
    with pytest.raises(BadInput) as exc:
        handler.put(id="exists", text="new", mode="create")
    msg = str(exc.value)
    assert str(pt_root) not in msg
    # Slug-form preferred for hints.
    assert "'exists'" in msg


def test_overview_path_field_is_relative_to_root(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """The overview's ``path:`` line must be relative to PRECIS_ROOT,
    never the absolute filesystem path."""
    _write(pt_root, "subdir/note.txt", "body.\n")
    out = handler.get(id="subdir--note")
    assert str(pt_root) not in out.body
    # The relative path appears (.txt extension preserved by ingest).
    assert "subdir/note.txt" in out.body


# ── `workspace` flag auto-applied on ingest ──────────────────────────


def test_workspace_flag_applied_on_first_ingest(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """Every prose-file ref under PRECIS_ROOT carries the
    ``workspace`` flag so the LLM can scope
    ``search(tags=['workspace'])`` to its working directory."""
    _write(pt_root, "note.txt", "hello.\n")
    handler.get(id="note")  # force first ingest
    ref = handler.store.get_ref(kind="plaintext", id="note")
    assert ref is not None
    assert handler.store.has_tag(ref.id, "FLAG", "workspace")


def test_workspace_flag_idempotent_on_re_ingest(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """Re-ingest must not duplicate the flag (``add_tag`` is an
    ``ON CONFLICT DO NOTHING`` insert). Exactly one row per (ref, flag).

    Phase 3 unification: ``ref_flags`` was folded into the canonical
    ``tags`` table as the ``FLAG`` namespace; the ``ref_tags`` join
    is what we count now.
    """
    _write(pt_root, "note.txt", "body.\n")
    handler.get(id="note")
    handler.get(id="note")  # mtime-match fast path
    handler.get(id="note")
    ref = handler.store.get_ref(kind="plaintext", id="note")
    assert ref is not None
    with handler.store.pool.connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM ref_tags rt JOIN tags t USING (tag_id) "
            "WHERE rt.ref_id = %s AND t.namespace = %s AND t.value = %s",
            (ref.id, "FLAG", "workspace"),
        ).fetchone()
    assert row is not None and row[0] == 1


def test_workspace_flag_survives_mtime_bump(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """Touching the file (same sha, new mtime) goes through the
    sha-match branch of ``ensure_ingested``. The flag must still
    be present after that path."""
    path = _write(pt_root, "note.txt", "body.\n")
    handler.get(id="note")
    # Rewrite with identical content but different mtime.
    import os
    import time

    time.sleep(0.01)
    path.write_text("body.\n", encoding="utf-8")  # same content
    now = time.time()
    os.utime(path, (now, now))
    handler.get(id="note")  # triggers sha-match fast path
    ref = handler.store.get_ref(kind="plaintext", id="note")
    assert ref is not None
    assert handler.store.has_tag(ref.id, "FLAG", "workspace")


def test_workspace_flag_survives_content_change(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """A real content change re-parses + re-inserts blocks (full
    ingest path). The flag must still be present after that path too."""
    _write(pt_root, "note.txt", "original.\n")
    handler.get(id="note")
    _write(pt_root, "note.txt", "completely rewritten.\n")
    handler.get(id="note")  # full ingest path
    ref = handler.store.get_ref(kind="plaintext", id="note")
    assert ref is not None
    assert handler.store.has_tag(ref.id, "FLAG", "workspace")


def test_workspace_flag_set_by_system(handler: PlaintextHandler, pt_root: Path) -> None:
    """Auto-applied tags must carry ``set_by='system'`` so audit
    queries can distinguish them from agent-authored tags."""
    _write(pt_root, "note.txt", "body.\n")
    handler.get(id="note")
    ref = handler.store.get_ref(kind="plaintext", id="note")
    assert ref is not None
    with handler.store.pool.connection() as conn:
        row = conn.execute(
            "SELECT rt.set_by FROM ref_tags rt JOIN tags t USING (tag_id) "
            "WHERE rt.ref_id = %s AND t.namespace = 'FLAG' AND t.value = 'workspace'",
            (ref.id,),
        ).fetchone()
    assert row is not None and row[0] == "system"


# ── td48771 Phase 3: cascade invariant ─────────────────────────────────
#
# Same guarantee as test_markdown_handler.py's twin: a body edit must
# never leave a stale chunk_embeddings row. Also covers ``tex`` (thin
# PlaintextHandler subclass, same re-ingest path) per this file's own
# "shared pipeline exercised here" convention.


def test_put_edit_cascades_stale_embedding_away(
    handler: PlaintextHandler, pt_root: Path
) -> None:
    """The ``hub`` fixture wires a MockEmbedder, so ingest embeds
    synchronously (test-harness convenience, not a worker pass) — the
    invariant to check post-edit is that no stale/orphaned row survives
    the old chunk_id, and the new one is freshly derived from the new
    text, not a leaked copy of the old vector. See test_markdown_handler
    .py's twin for the file-kind rationale."""
    _write(pt_root, "doc.txt", "First paragraph with fox.\n")
    handler.get(id="doc")  # force ingest — embeds synchronously
    ref = handler.store.get_ref(kind="plaintext", id="doc")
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

    fresh_ref = handler.store.get_ref(kind="plaintext", id="doc")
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
    assert new_vector != old_vector


@pytest.mark.parametrize("selector", ["", "~1", "~L3-3"])
@pytest.mark.parametrize("kind", ["plaintext", "markdown", "tex"])
def test_delete_dry_run_previews_and_keeps_file(
    hub: Hub, pt_root: Path, selector: str, kind: str
) -> None:
    from precis.handlers.markdown import MarkdownHandler
    from precis.handlers.tex import TexHandler

    classes = {
        "plaintext": PlaintextHandler,
        "markdown": MarkdownHandler,
        "tex": TexHandler,
    }
    handler = classes[kind](hub=hub, root=pt_root)
    extension = {"plaintext": "txt", "markdown": "md", "tex": "tex"}[kind]
    text = "keep me.\n\ndrop me.\n"
    path = _write(pt_root, f"doc.{extension}", text)
    out = handler.delete(id=f"doc{selector}", dry_run=True)
    assert "doc" in out.body
    assert ("region" if selector else "file") in out.body
    if selector:
        assert "Would delete" in out.body
        assert "lines" in out.body
    else:
        # The whole-file preview names the delete's full effect —
        # ref and retire — not just a line count (gr676962).
        assert "would delete file 'doc'" in out.body
        assert "nothing retired" in out.body
    assert path.read_text(encoding="utf-8") == text
    assert handler.store.get_ref(kind=kind, id="doc") is None


def _delete_runtime(store: Store, root: Path) -> PrecisRuntime:
    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.embedder import MockEmbedder

    return PrecisRuntime(
        config=PrecisConfig(),
        hub=boot(
            store=store,
            embedder=MockEmbedder(dim=store.embedding_dim()),
            precis_root=str(root),
        ),
    )


def test_delete_refusal_hint_uses_args_confirm(store: Store, pt_root: Path) -> None:
    from precis.tools import core as tools_core
    from tests.hintcheck import extract_hints, parse_hint

    path = _write(pt_root, "doc.txt", "hello\n")
    runtime = _delete_runtime(store, pt_root)
    refusal = runtime.dispatch("delete", {"kind": "plaintext", "id": "doc"})
    hint = next(h for h in extract_hints(refusal, whole_body=True) if "confirm" in h)
    verb, kwargs = parse_hint(hint)
    assert verb == "delete"
    assert kwargs["args"] == {"confirm": "delete-file-doc"}
    # Replay the hint through the registered delete tool — the wrapper
    # folds ``args=`` into the ``__extras__`` payload key dispatch reads
    # (tools/core.py), so this covers the public call shape end to end
    # rather than a hand-translated payload.
    tools_core._runtime = runtime
    try:
        result = tools_core.delete(**kwargs)
    finally:
        tools_core._runtime = None
    assert "deleted file 'doc'" in str(result)
    assert not path.exists()


@pytest.mark.parametrize(
    ("kind", "filename", "source"),
    [
        ("markdown", "doc.md", "# Title\n\nBody.\n"),
        ("plaintext", "doc.txt", "First paragraph.\n\nSecond paragraph.\n"),
        ("tex", "doc.tex", "\\section{Title}\n\nBody.\n"),
    ],
)
def test_empty_file_with_full_source_find_replace(
    store: Store,
    pt_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    filename: str,
    source: str,
) -> None:
    from precis.tools import core as tools_core

    path = _write(pt_root, filename, source)
    runtime = _delete_runtime(store, pt_root)
    runtime.dispatch("get", {"kind": kind, "id": "doc/raw"})
    ref = store.get_ref(kind=kind, id="doc")
    assert ref is not None
    assert store.chunks.count_chunks(ref.id) > 0
    monkeypatch.setattr(tools_core, "_runtime", runtime)
    tools_core.edit(kind=kind, id="doc", mode="find-replace", find=source, text="")
    assert path.read_bytes() == b""
    updated = store.get_ref(kind=kind, id="doc")
    assert updated is not None and updated.id == ref.id
    assert store.chunks.count_chunks(ref.id) == 0


def test_delete_region_refuses_reason(handler: PlaintextHandler, pt_root: Path) -> None:
    """``reason=`` records why on a whole-file retire's ``deleted`` ref
    event — a region delete rewrites the file and retires nothing, so
    it must refuse loudly instead of silently dropping the kwarg
    (td740049 review of gr676962)."""
    _write(pt_root, "doc.txt", "keep.\n\ndrop.\n")
    with pytest.raises(BadInput, match="reason=") as exc_info:
        handler.delete(id="doc~1", reason="cleanup")
    # The retry hint replays the caller's own selector (not a literal
    # ~SLUG placeholder) and preview flag so the retry drops only
    # reason= (td740049 review of gr676962).
    assert exc_info.value.next == 'destroy {"path": "plaintext/delete", "id": "doc~1"}'
    # The dry-run preview refuses it too — a preview of a call that
    # would refuse is itself a refusal.
    with pytest.raises(BadInput, match="reason=") as exc_info:
        handler.delete(id="doc~1", dry_run=True, reason="cleanup")
    assert exc_info.value.next == (
        'destroy {"path": "plaintext/delete", "id": "doc~1", "dry_run": true}'
    )


@pytest.mark.parametrize("ingested", [False, True])
def test_delete_file_dry_run_is_noop(
    store: Store, pt_root: Path, ingested: bool
) -> None:
    path = _write(pt_root, "doc.txt", "first\n\nsecond\n")
    runtime = _delete_runtime(store, pt_root)
    if ingested:
        runtime.dispatch("get", {"kind": "plaintext", "id": "doc"})
    ref = store.get_ref(kind="plaintext", id="doc")
    assert (ref is not None) == ingested, (
        "the ingested=True leg must ingest — otherwise it silently "
        "exercises the no-ref path"
    )
    events = store.events_for(ref.id) if ref else []
    result = runtime.dispatch(
        "delete",
        {
            "kind": "plaintext",
            "id": "doc",
            "dry_run": True,
            "reason": "cleanup",
            "__extras__": {"confirm": "delete-file-doc"},
        },
    )
    if ref:
        n = store.chunks.count_chunks(ref.id)
        assert f"would delete file 'doc' and retire ref {ref.id} ({n} chunks)" in result
        assert store.events_for(ref.id) == events
    else:
        assert "no ref was ingested, nothing retired" in result
        # reason= has no ref event to record on — the preview says so
        # rather than dropping it silently (td740049 review).
        assert "reason= would go unrecorded" in result
    assert path.read_text(encoding="utf-8") == "first\n\nsecond\n"
    assert store.get_ref(kind="plaintext", id="doc") == ref


@pytest.mark.parametrize("ingested", [False, True])
def test_delete_file_ack_names_ref_state(
    store: Store, pt_root: Path, ingested: bool
) -> None:
    path = _write(pt_root, "doc.txt", "hello\n")
    runtime = _delete_runtime(store, pt_root)
    if ingested:
        runtime.dispatch("get", {"kind": "plaintext", "id": "doc"})
    ref = store.get_ref(kind="plaintext", id="doc")
    assert (ref is not None) == ingested, (
        "the ingested=True leg must ingest — otherwise it silently "
        "exercises the no-ref path"
    )
    result = runtime.dispatch(
        "delete",
        {
            "kind": "plaintext",
            "id": "doc",
            "reason": "cleanup",
            "__extras__": {"confirm": "delete-file-doc"},
        },
    )
    if ref:
        assert f"deleted file 'doc' + retired its plaintext ref id={ref.id}" in result
        retired = store.get_ref(kind="plaintext", id="doc", include_deleted=True)
        assert retired is not None and retired.retired_at is not None
        event = next(e for e in store.events_for(ref.id) if e.event == "deleted")
        assert event.payload["reason"] == "cleanup"
    else:
        # No ref means no 'deleted' event — the ack must say the
        # caller's reason= went unrecorded (td740049 review).
        assert (
            "deleted file 'doc' (no ref was ingested, nothing retired; "
            "reason= went unrecorded — no ref event to record it on)" in result
        )
    assert not path.exists()
