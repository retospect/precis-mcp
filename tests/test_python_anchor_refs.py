"""Tests for python-symbol anchor refs (gr702978).

A ``python:<dotted.qualname>`` mention in a note or draft mints a lazy
anchor ``refs(kind='python', slug=<qualname>)`` on first mention
(validated against the live code index), the mention edge lands on that
anchor, and get/eye show the inbound notes. A linked symbol that drops
out of the index renders a "gone" stub instead of a bare NotFound.

The grammar/mint/handler-rendering tests are DB-free (a tiny repo in
``tmp_path`` plus duck-typed fakes where a store is needed); the store
and end-to-end mention tests use the ``store`` fixture.
"""

from __future__ import annotations

import re
import textwrap
from pathlib import Path
from typing import Any

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput, NotFound
from precis.handlers.python import PythonHandler
from precis.utils import mentions

# ---------------------------------------------------------------------------
# Grammar
# ---------------------------------------------------------------------------


class TestQualnameGrammar:
    def test_dotted_mention_extracted(self) -> None:
        body = (
            "see python:precis.handlers._memory_link_receipt.MentionSync for the sync"
        )
        assert mentions.extract_python_qualnames(body) == [
            "precis.handlers._memory_link_receipt.MentionSync"
        ]

    def test_requires_at_least_one_dot(self) -> None:
        assert mentions.extract_python_qualnames("python:logging is stdlib") == []
        assert mentions.extract_python_qualnames("python:word") == []

    def test_dedup_appearance_order(self) -> None:
        body = "python:pkg.b then python:pkg.a and python:pkg.b again"
        assert mentions.extract_python_qualnames(body) == ["pkg.b", "pkg.a"]

    def test_module_mention_resolves_too(self) -> None:
        # A module qualname is a symbol in the index (the module symbol).
        assert mentions.extract_python_qualnames("python:pkg.runner runs it") == [
            "pkg.runner"
        ]

    def test_trailing_punctuation_not_captured(self) -> None:
        assert mentions.extract_python_qualnames("(python:pkg.mod.Sym).") == [
            "pkg.mod.Sym"
        ]

    def test_extract_handles_pushes_full_qualname(self) -> None:
        body = "see python:pkg.mod.Sym and memory:42"
        handles = mentions.extract_handles(body)
        assert ("python", "pkg.mod.Sym", None) in handles
        # No partial first-segment claim from the generic REF_PATTERN pass.
        assert ("python", "pkg", None) not in handles
        assert ("memory", "42", None) in handles

    def test_extract_handles_python_single_word_dropped(self) -> None:
        # No anchor can exist for a dotless slug; the mention stays prose.
        assert mentions.extract_handles("python:word") == []


# ---------------------------------------------------------------------------
# mint_python_mentions (duck-typed store + handler, no DB)
# ---------------------------------------------------------------------------


class _FakeStore:
    def __init__(self) -> None:
        self.minted: list[tuple[str, str | None, str | None]] = []

    def ensure_python_ref(
        self,
        qualname: str,
        *,
        alias: str | None = None,
        file: str | None = None,
    ) -> int:
        self.minted.append((qualname, alias, file))
        return 1


class _FakePyHandler:
    def __init__(self, known: dict[str, tuple[str, str]]) -> None:
        self.known = known

    def symbol_anchor(self, qualname: str) -> tuple[str, str] | None:
        return self.known.get(qualname)


class TestMintPythonMentions:
    def test_mints_only_validated_qualnames(self) -> None:
        store = _FakeStore()
        handler = _FakePyHandler({"pkg.mod.Sym": ("r", "pkg/mod.py")})
        mentions.mint_python_mentions(
            store, "python:pkg.mod.Sym and python:pkg.ghost.Nope", handler
        )
        assert store.minted == [("pkg.mod.Sym", "r", "pkg/mod.py")]

    def test_no_handler_mints_nothing(self) -> None:
        store = _FakeStore()
        mentions.mint_python_mentions(store, "python:pkg.mod.Sym", None)
        assert store.minted == []

    def test_store_without_ensure_is_a_noop(self) -> None:
        mentions.mint_python_mentions(object(), "python:pkg.mod.Sym", object())

    def test_handler_failure_skips_that_mention(self) -> None:
        class _Boom:
            def symbol_anchor(self, qualname: str) -> None:
                raise RuntimeError("index down")

        store = _FakeStore()
        mentions.mint_python_mentions(store, "python:pkg.mod.Sym", _Boom())
        assert store.minted == []


# ---------------------------------------------------------------------------
# Handler-side anchor machinery (tiny repo, duck-typed store)
# ---------------------------------------------------------------------------


def _write(repo: Path, rel: str, content: str) -> Path:
    f = repo / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")
    return f


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _write(tmp_path, "pkg/__init__.py", '"""pkg — the sample package."""\n')
    _write(
        tmp_path,
        "pkg/runner.py",
        '''
        """The runner module."""

        def target(x: int) -> int:
            """Run the thing."""
            return x + 1
        ''',
    )
    return tmp_path


@pytest.fixture
def handler(repo: Path) -> PythonHandler:
    return PythonHandler(hub=Hub(), roots={"r": repo})


class _FakeRef:
    def __init__(
        self, ref_id: int, kind: str, title: str, meta: dict[str, Any] | None = None
    ) -> None:
        self.id = ref_id
        self.ref_id = ref_id
        self.kind = kind
        self.title = title
        self.public_id = title
        self.meta = meta or {}


class _FakeLink:
    def __init__(self, src_ref_id: int) -> None:
        self.src_ref_id = src_ref_id


class _AnchorStore:
    """Duck-typed stand-in for the store bits the anchor machinery reads."""

    def __init__(self, anchor: _FakeRef | None, citing: list[_FakeRef]) -> None:
        self._anchor = anchor
        self._citing = citing

    def python_symbol_ref_id(self, qualname: str) -> int | None:
        if self._anchor is None:
            return None
        return int(self._anchor.ref_id)

    def links_for(self, ref_id: int, *, direction: str = "both") -> list[_FakeLink]:
        return [_FakeLink(r.ref_id) for r in self._citing]

    def fetch_refs_by_ids(
        self, ref_ids: Any, *, include_deleted: bool = True
    ) -> dict[int, _FakeRef]:
        return {r.ref_id: r for r in self._citing}

    def get_ref(self, *, kind: str, id: Any, include_deleted: bool = False) -> Any:
        if kind == "python" and self._anchor is not None and id == self._anchor.title:
            return self._anchor
        return None


def _bound(handler: PythonHandler, store: _AnchorStore) -> PythonHandler:
    """Bind a duck-typed store the way a booted hub would."""
    setattr(handler, "store", store)
    return handler


class TestSymbolAnchor:
    def test_resolves_known_qualname(self, handler: PythonHandler) -> None:
        assert handler.symbol_anchor("pkg.runner.target") == ("r", "pkg/runner.py")

    def test_module_qualname(self, handler: PythonHandler) -> None:
        assert handler.symbol_anchor("pkg.runner") == ("r", "pkg/runner.py")

    def test_unknown_qualname(self, handler: PythonHandler) -> None:
        assert handler.symbol_anchor("pkg.runner.ghost") is None
        assert handler.symbol_anchor("other.mod.f") is None


class TestInboundNotesRendering:
    def test_get_shows_notes_section(self, handler: PythonHandler, repo: Path) -> None:
        anchor = _FakeRef(7, "python", "pkg.runner.target", {"alias": "r"})
        citing = _FakeRef(9, "memory", "MentionSync keeps mentions honest")
        _bound(handler, _AnchorStore(anchor, [citing]))
        body = handler.get(id="r::pkg.runner.target").body
        assert "— notes citing this symbol —" in body
        assert "me9" in body
        assert "MentionSync keeps mentions honest" in body

    def test_get_without_anchor_has_no_notes_section(
        self, handler: PythonHandler
    ) -> None:
        _bound(handler, _AnchorStore(None, []))
        body = handler.get(id="r::pkg.runner.target").body
        assert "notes citing this symbol" not in body

    def test_get_with_storeless_hub_is_silent(self, handler: PythonHandler) -> None:
        body = handler.get(id="r::pkg.runner.target").body
        assert "notes citing this symbol" not in body

    def test_eye_shows_notes_at_hop1(self, handler: PythonHandler) -> None:
        anchor = _FakeRef(7, "python", "pkg.runner.target")
        citing = _FakeRef(9, "memory", "a note")
        _bound(handler, _AnchorStore(anchor, [citing]))
        body = handler.eye(id="r::pkg.runner.target", extent="fisheye+1hop").body
        assert "— notes citing this symbol —" in body
        assert "me9" in body

    def test_eye_summary_rung_omits_notes(self, handler: PythonHandler) -> None:
        anchor = _FakeRef(7, "python", "pkg.runner.target")
        citing = _FakeRef(9, "memory", "a note")
        _bound(handler, _AnchorStore(anchor, [citing]))
        body = handler.eye(id="r::pkg.runner.target", extent="summary").body
        assert "notes citing this symbol" not in body

    def test_rows_cap_with_overflow(self, handler: PythonHandler) -> None:
        anchor = _FakeRef(7, "python", "pkg.runner.target")
        citing = [_FakeRef(100 + i, "memory", f"note {i}") for i in range(12)]
        _bound(handler, _AnchorStore(anchor, citing))
        body = handler.get(id="r::pkg.runner.target").body
        assert "… +4 more" in body
        assert "note 11" not in body


class TestGoneStub:
    def test_gone_symbol_renders_stub(self, handler: PythonHandler) -> None:
        anchor = _FakeRef(
            7, "python", "pkg.runner.ghost", {"alias": "r", "file": "pkg/runner.py"}
        )
        citing = _FakeRef(9, "memory", "why the ghost mattered")
        _bound(handler, _AnchorStore(anchor, [citing]))
        body = handler.get(id="r::pkg.runner.ghost").body
        assert body.startswith("# gone: r::pkg.runner.ghost")
        assert "python:pkg.runner.ghost" in body
        assert "py7" not in body
        assert "why the ghost mattered" in body
        assert "last seen as r/pkg/runner.py" in body

    def test_gone_symbol_eye_renders_stub(self, handler: PythonHandler) -> None:
        anchor = _FakeRef(7, "python", "pkg.runner.ghost")
        _bound(handler, _AnchorStore(anchor, []))
        body = handler.eye(id="r::pkg.runner.ghost", extent="fisheye+1hop").body
        assert body.startswith("# gone: r::pkg.runner.ghost")

    def test_unknown_symbol_without_anchor_still_notfound(
        self, handler: PythonHandler
    ) -> None:
        _bound(handler, _AnchorStore(None, []))
        with pytest.raises(NotFound):
            handler.get(id="r::pkg.runner.ghost")
        with pytest.raises(NotFound):
            handler.eye(id="r::pkg.runner.ghost", extent="fisheye+1hop")

    def test_stub_carries_rename_hints(self, handler: PythonHandler) -> None:
        anchor = _FakeRef(7, "python", "pkg.runner.targets")
        _bound(handler, _AnchorStore(anchor, []))
        body = handler.get(id="r::pkg.runner.targets").body
        assert "did you mean" in body
        assert "r::pkg.runner.target" in body


# ---------------------------------------------------------------------------
# Store + end-to-end (real DB)
# ---------------------------------------------------------------------------


@pytest.fixture
def py_kind(store: Any) -> None:
    store.upsert_kinds([PythonHandler.spec])


class TestEnsurePythonRef:
    def test_mint_then_probe(self, store: Any, py_kind: None) -> None:
        rid = store.ensure_python_ref(
            "pkg.runner.target", alias="r", file="pkg/runner.py"
        )
        assert rid > 0
        assert store.ensure_python_ref("pkg.runner.target") == rid
        assert store.python_symbol_ref_id("pkg.runner.target") == rid
        assert store.python_symbol_ref_id("pkg.runner.ghost") is None
        ref = store.get_ref(kind="python", id="pkg.runner.target")
        assert ref is not None
        assert ref.meta.get("alias") == "r"
        assert ref.meta.get("file") == "pkg/runner.py"

    def test_anchor_resolves_as_handle_cite(self, store: Any, py_kind: None) -> None:
        rid = store.ensure_python_ref("pkg.runner.target")
        # The slug registered a cite_key identifier row: the generic
        # kind:id resolution path sees the anchor.
        from precis.utils.mentions import resolve_handle_ref

        assert resolve_handle_ref(store, "pkg.runner.target").id == rid


class TestMentionEndToEnd:
    def test_note_mention_links_anchor(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        hub = Hub(store=store)
        py = PythonHandler(hub=hub, roots={"r": repo})
        py._register_with(hub)
        body = "the sync lives in python:pkg.runner.target"
        mentions.mint_python_mentions(store, body, py)
        rid = store.python_symbol_ref_id("pkg.runner.target")
        assert rid is not None
        targets = mentions.resolve_link_targets(store, body)
        assert any(t.dst_ref_id == rid for t in targets)

    def test_unknown_mention_mints_nothing(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        hub = Hub(store=store)
        py = PythonHandler(hub=hub, roots={"r": repo})
        mentions.mint_python_mentions(store, "python:pkg.runner.ghost", py)
        assert store.python_symbol_ref_id("pkg.runner.ghost") is None


class TestLinkVerb:
    def test_link_add_edge(self, store: Any, py_kind: None, repo: Path) -> None:
        hub = Hub(store=store)
        py = PythonHandler(hub=hub, roots={"r": repo})
        py._register_with(hub)
        other = store.insert_ref(kind="todo", slug=None, title="follow up")
        resp = py.link(id="r::pkg.runner.target", target=f"td{other.id}")
        assert "+1 link" in resp.body
        rid = store.python_symbol_ref_id("pkg.runner.target")
        # link(kind, id=<symbol>, target=...) makes the symbol the edge
        # source, same as every other kind's link verb.
        outbound = store.links_for(rid, direction="out")
        assert any(l.dst_ref_id == other.id for l in outbound)
        # And the reverse direction is what the inbound-notes section reads.
        store.add_link(src_ref_id=other.id, dst_ref_id=rid, relation="related-to")
        inbound = store.links_for(rid, direction="in")
        assert any(l.src_ref_id == other.id for l in inbound)

    def test_link_unknown_symbol_refuses(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        hub = Hub(store=store)
        py = PythonHandler(hub=hub, roots={"r": repo})
        py._register_with(hub)
        other = store.insert_ref(kind="todo", slug=None, title="follow up")
        with pytest.raises(NotFound):
            py.link(id="r::pkg.runner.ghost", target=f"td{other.id}")
        assert store.python_symbol_ref_id("pkg.runner.ghost") is None

    def test_python_target_mints_via_apply_link_ops(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        from precis.utils.link_target import mint_lazy_link_target

        hub = Hub(store=store)
        py = PythonHandler(hub=hub, roots={"r": repo})
        hub.register_handler("python", py)
        mint_lazy_link_target("python:pkg.runner.target", store=store, hub=hub)
        assert store.python_symbol_ref_id("pkg.runner.target") is not None
        with pytest.raises(NotFound):
            mint_lazy_link_target("python:pkg.runner.ghost", store=store, hub=hub)

    def test_python_target_alias_prefix_mints_bare_qualname(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        # gr743222: search rows print '<alias>::<qualname>' handles, so a
        # link target carrying that prefix must mint and resolve the same
        # bare-qualname anchor the plain target does.
        from precis.utils.link_target import mint_lazy_link_target, parse_link_target

        hub = Hub(store=store)
        py = PythonHandler(hub=hub, roots={"r": repo})
        hub.register_handler("python", py)
        mint_lazy_link_target("python:r::pkg.runner.target", store=store, hub=hub)
        rid = store.python_symbol_ref_id("pkg.runner.target")
        assert rid is not None
        assert (
            parse_link_target("python:r::pkg.runner.target", store=store).ref_id == rid
        )

    def test_python_target_wrong_alias_refuses(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        from precis.utils.link_target import mint_lazy_link_target

        hub = Hub(store=store)
        py = PythonHandler(hub=hub, roots={"r": repo})
        hub.register_handler("python", py)
        with pytest.raises(NotFound, match="no python root"):
            mint_lazy_link_target(
                "python:other::pkg.runner.target", store=store, hub=hub
            )
        assert store.python_symbol_ref_id("pkg.runner.target") is None

    def test_memory_link_to_search_printed_python_handle(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        # The gr743222 call shape — link(kind='memory', id=<note>, target=
        # 'python:<alias>::<qualname>') — through apply_link_ops, the door
        # every non-python link verb delegates to.
        from precis.utils.link_tag_ops import apply_link_ops

        hub = Hub(store=store)
        py = PythonHandler(hub=hub, roots={"r": repo})
        hub.register_handler("python", py)
        note = store.insert_ref(kind="memory", slug=None, title="the note")
        n_added, n_removed, proposals = apply_link_ops(
            store,
            note.id,
            link="python:r::pkg.runner.target",
            unlink=None,
            rel="derived-from",
            hub=hub,
        )
        assert (n_added, n_removed) == (1, 0)
        rid = store.python_symbol_ref_id("pkg.runner.target")
        assert rid is not None
        outbound = store.links_for(note.id, direction="out")
        assert any(l.dst_ref_id == rid for l in outbound)

    def test_memory_link_two_roots_same_qualname(
        self, store: Any, py_kind: None, repo: Path, tmp_path_factory: Any
    ) -> None:
        # Two roots hold the same qualname: a handle printed for the later
        # root ('z') must validate against z, not the alphabetical first.
        # Goes through MemoryHandler.link (NumericRefHandler._link), the
        # single-memory door. A typo'd alias refuses on unlink as on add.
        from precis.handlers.memory import MemoryHandler

        other = tmp_path_factory.mktemp("other")
        _write(other, "pkg/__init__.py", '"""pkg."""\n')
        _write(other, "pkg/runner.py", "def target(x: int) -> int:\n    return x\n")
        hub = Hub(store=store)
        hub.register_handler(
            "python", PythonHandler(hub=hub, roots={"a": repo, "z": other})
        )
        mem = MemoryHandler(hub=hub)
        note = store.insert_ref(kind="memory", slug=None, title="the note")
        h = note.id
        mem.link(id=h, target="python:z::pkg.runner.target", rel="derived-from")
        rid = store.python_symbol_ref_id("pkg.runner.target")
        assert rid is not None
        assert store.get_ref(kind="python", id="pkg.runner.target").meta["alias"] == "z"
        assert any(
            l.dst_ref_id == rid for l in store.links_for(note.id, direction="out")
        )
        with pytest.raises(NotFound, match="no python root"):
            mem.link(id=h, target="python:typo::pkg.runner.target", mode="remove")
        assert any(
            l.dst_ref_id == rid for l in store.links_for(note.id, direction="out")
        )
        mem.link(id=h, target="python:z::pkg.runner.target", mode="remove")
        assert not store.links_for(note.id, direction="out")

    @pytest.mark.parametrize("kind", ["memory", "rxn"])
    def test_link_rejects_invalid_python_aliases(
        self, store: Any, py_kind: None, repo: Path, kind: str
    ) -> None:
        from precis.handlers.memory import MemoryHandler
        from precis.handlers.rxn import RxnHandler

        hub = Hub(store=store)
        hub.register_handler("python", PythonHandler(hub=hub, roots={"r": repo}))
        if kind == "rxn":
            store.upsert_kinds([RxnHandler.spec])
        handler = RxnHandler(hub=hub) if kind == "rxn" else MemoryHandler(hub=hub)
        slug = "reaction" if kind == "rxn" else None
        ref = store.insert_ref(kind=kind, slug=slug, title="source")
        source = slug if slug is not None else ref.id
        target = "python:r::pkg.runner.target"
        handler.link(id=source, target=target)
        for mode in ("add", "remove"):
            with pytest.raises(BadInput, match="requires a root alias"):
                handler.link(id=source, target="python:::pkg.runner.target", mode=mode)
            with pytest.raises(NotFound, match="no python root"):
                handler.link(
                    id=source, target="python:typo::pkg.runner.target", mode=mode
                )
        assert len(store.links_for(ref.id, direction="out")) == 1
        handler.link(id=source, target=target, mode="remove")
        assert not store.links_for(ref.id, direction="out")

    def test_python_target_module_member_form(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        # gr743290: 'python:<module>::<member>' — the pytest-style spelling
        # a caller writes when '::' joins a dotted module path and its
        # member, not a root alias and a qualname — mints and resolves the
        # joined qualname's anchor.
        from precis.utils.link_target import (
            canonical_python_target,
            mint_lazy_link_target,
            parse_link_target,
        )

        hub = Hub(store=store)
        py = PythonHandler(hub=hub, roots={"r": repo})
        hub.register_handler("python", py)
        t = canonical_python_target("python:pkg.runner::target", hub=hub)
        assert t == "python:pkg.runner.target"
        mint_lazy_link_target(t, store=store, hub=hub)
        rid = store.python_symbol_ref_id("pkg.runner.target")
        assert rid is not None
        assert parse_link_target(t, store=store).ref_id == rid

    def test_registered_dotted_root_wins_over_join(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        # A registered dotted alias is a root, never a module path: the
        # target is left alone, so it acts on the right-hand qualname even
        # when a joined anchor with that slug exists.
        from precis.utils.link_target import canonical_python_target

        hub = Hub(store=store)
        py = PythonHandler(hub=hub, roots={"pkg.runner": repo})
        hub.register_handler("python", py)
        t = "python:pkg.runner::pkg.runner.target"
        assert canonical_python_target(t, hub=hub) == t
        store.ensure_python_ref("pkg.runner.pkg.runner.target", alias="r", file="x.py")
        assert canonical_python_target(t, hub=hub, store=store, remove=True) == t

    def test_unregistered_module_member_remove_ignores_rhs_only_anchor(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        # Only the right-hand anchor exists: 'pkg.ghost::pkg.runner.target'
        # must not unlink that symbol through the bare-qualname fallback.
        from precis.handlers.memory import MemoryHandler

        hub = Hub(store=store)
        hub.register_handler("python", PythonHandler(hub=hub, roots={"r": repo}))
        mem = MemoryHandler(hub=hub)
        note = store.insert_ref(kind="memory", slug=None, title="the note")
        mem.link(id=note.id, target="python:r::pkg.runner.target", rel="derived-from")
        with pytest.raises(NotFound, match="no python root"):
            mem.link(
                id=note.id,
                target="python:pkg.ghost::pkg.runner.target",
                mode="remove",
            )
        assert store.links_for(note.id, direction="out")

    def test_python_target_module_member_miss_still_refuses(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        # A dotted non-root that dots into no symbol is still the wrong
        # root it reads as — the same refusal a typo'd alias gets.
        from precis.utils.link_target import mint_lazy_link_target

        hub = Hub(store=store)
        py = PythonHandler(hub=hub, roots={"r": repo})
        hub.register_handler("python", py)
        with pytest.raises(NotFound, match="no python root"):
            mint_lazy_link_target("python:pkg.ghost::nope", store=store, hub=hub)
        assert store.python_symbol_ref_id("pkg.ghost.nope") is None

    def test_memory_link_module_member_roundtrip(
        self, store: Any, py_kind: None, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The gr743290 call shape end to end — link(kind='memory', id=<note>,
        # target='python:<module>::<member>') adds the edge under the joined
        # anchor and removes it under the same spelling (the remove door's
        # alias check applies the same reinterpretation).
        from precis.handlers import memory

        targets = []
        parse = memory.parse_link_target

        def record_target(target: str, **kwargs: Any) -> Any:
            targets.append(target)
            return parse(target, **kwargs)

        monkeypatch.setattr(memory, "parse_link_target", record_target)

        hub = Hub(store=store)
        hub.register_handler("python", PythonHandler(hub=hub, roots={"r": repo}))
        mem = memory.MemoryHandler(hub=hub)
        note = store.insert_ref(kind="memory", slug=None, title="the note")
        mem.link(id=note.id, target="python:pkg.runner::target", rel="derived-from")
        assert targets == ["python:pkg.runner.target"]
        rid = store.python_symbol_ref_id("pkg.runner.target")
        assert rid is not None
        assert any(
            l.dst_ref_id == rid for l in store.links_for(note.id, direction="out")
        )
        targets.clear()
        mem.link(id=note.id, target="python:pkg.runner::target", mode="remove")
        assert targets and all(t == "python:pkg.runner.target" for t in targets)
        assert not store.links_for(note.id, direction="out")

    def test_module_member_unlink_refuses_non_symbol_join(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        # A dotted non-root whose join is neither a live symbol nor an
        # existing anchor stays refused on remove — the reinterpretation
        # rescues real qualnames only, not every dotted left side.
        from precis.handlers.memory import MemoryHandler

        hub = Hub(store=store)
        hub.register_handler("python", PythonHandler(hub=hub, roots={"r": repo}))
        mem = MemoryHandler(hub=hub)
        note = store.insert_ref(kind="memory", slug=None, title="the note")
        with pytest.raises(NotFound, match="no python root"):
            mem.link(id=note.id, target="python:pkg.ghost::nope", mode="remove")

    def test_python_link_id_module_member_form(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        # The id side of link(kind='python') applies the same
        # reinterpretation: 'pkg.runner::target' names
        # 'pkg.runner.target'.
        hub = Hub(store=store)
        py = PythonHandler(hub=hub, roots={"r": repo})
        py._register_with(hub)
        other = store.insert_ref(kind="todo", slug=None, title="follow up")
        resp = py.link(id="pkg.runner::target", target=f"td{other.id}")
        assert "+1 link" in resp.body
        rid = store.python_symbol_ref_id("pkg.runner.target")
        assert rid is not None
        assert any(
            l.dst_ref_id == other.id for l in store.links_for(rid, direction="out")
        )

    def test_python_link_id_dotted_ghost_lhs_refuses(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        # A dotted non-root left side with no joined symbol must not fall
        # back to the right side alone.
        hub = Hub(store=store)
        py = PythonHandler(hub=hub, roots={"r": repo})
        py._register_with(hub)
        other = store.insert_ref(kind="todo", slug=None, title="follow up")
        with pytest.raises(NotFound):
            py.link(id="pkg.ghost::pkg.runner.target", target=f"td{other.id}")
        assert store.python_symbol_ref_id("pkg.runner.target") is None

    def test_memory_put_dry_run_module_member(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        from precis.handlers.memory import MemoryHandler

        hub = Hub(store=store)
        hub.register_handler("python", PythonHandler(hub=hub, roots={"r": repo}))
        mem = MemoryHandler(hub=hub)
        resp = mem.put(
            text="a note on the runner",
            link="python:pkg.runner::target",
            rel="derived-from",
            dry_run=True,
        )
        assert "no python ref yet" in resp.body

    def test_python_link_id_checks_only_named_root(
        self, store: Any, py_kind: None, repo: Path, tmp_path: Path
    ) -> None:
        empty_root = tmp_path / "empty"
        _write(empty_root, "pkg/__init__.py", "")
        hub = Hub(store=store)
        py = PythonHandler(hub=hub, roots={"root.a": empty_root, "root_b": repo})
        py._register_with(hub)
        other = store.insert_ref(kind="todo", slug=None, title="follow up")

        with pytest.raises(NotFound, match=r"python root 'root\.a'"):
            py.link(id="root.a::pkg.runner.target", target=f"td{other.id}")
        assert store.python_symbol_ref_id("pkg.runner.target") is None

        resp = py.link(id="root_b::pkg.runner.target", target=f"td{other.id}")
        assert "+1 link" in resp.body

    @pytest.mark.parametrize("mode", ["add", "remove"])
    def test_python_link_id_refuses_missing_boot_checkout(
        self,
        store: Any,
        py_kind: None,
        repo: Path,
        monkeypatch: pytest.MonkeyPatch,
        mode: str,
    ) -> None:
        from precis.dispatch import boot

        monkeypatch.delenv("PRECIS_PYTHON_ROOTS", raising=False)
        missing = repo / "gone"
        hub = boot(
            store=store,
            python_roots=f"r:{repo},pkg.runner:{missing}",
            boot_writes=False,
        )
        py = hub.handlers["python"]
        assert py.symbol_anchor("pkg.runner.target") is not None
        other = store.insert_ref(kind="todo", slug=None, title="follow up")
        joined = store.ensure_python_ref(
            "pkg.runner.target", alias="r", file="pkg/runner.py"
        )
        if mode == "remove":
            store.add_link(src_ref_id=joined, dst_ref_id=other.id)

        with pytest.raises(NotFound, match="configured but its checkout"):
            py.link(id="pkg.runner::target", target=f"td{other.id}", mode=mode)

        expected = {other.id} if mode == "remove" else set()
        assert {
            edge.dst_ref_id for edge in store.links_for(joined, direction="out")
        } == (expected)

    def test_todo_link_ack_survives_symbol_disappearing(
        self, store: Any, py_kind: None, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from precis.handlers.todo import TodoHandler
        from precis.response import Response

        hub = Hub(store=store)
        py = PythonHandler(hub=hub, roots={"r": repo})
        hub.register_handler("python", py)
        todo = store.insert_ref(kind="todo", slug=None, title="the work item")
        handler = TodoHandler(hub=hub)
        link = handler._link

        def missing_symbol(*args: Any, **kwargs: Any) -> None:
            return None

        def link_then_hide_symbol(**kwargs: Any) -> Response:
            resp = link(**kwargs)
            monkeypatch.setattr(py, "symbol_anchor", missing_symbol)
            return resp

        monkeypatch.setattr(handler, "_link", link_then_hide_symbol)
        resp = handler.link(id=todo.id, target="python:pkg.runner::target")
        assert resp.body.startswith("linked"), resp.body
        rid = store.python_symbol_ref_id("pkg.runner.target")
        assert rid is not None
        assert any(
            l.dst_ref_id == rid for l in store.links_for(todo.id, direction="out")
        )

    def test_checklist_remove_no_graph_ref_uses_canonical_target(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        # td777008 review (gr743290): removing from a checklist that
        # never minted a graph ref validates the target without
        # apply_link_ops — the raw 'module::member' spelling failed there
        # even though the joined anchor exists.
        from precis.handlers.checklist import ChecklistHandler

        hub = Hub(store=store)
        hub.register_handler("python", PythonHandler(hub=hub, roots={"r": repo}))
        store.ensure_python_ref("pkg.runner.target", alias="r", file="pkg/runner.py")
        handler = ChecklistHandler(hub=hub)
        handler.put(
            id="cl",
            items=[
                {
                    "name": "item-one",
                    "severity": "blocking",
                    "decidability": "judgment",
                    "prevents": "the thing breaks if this is skipped",
                }
            ],
        )
        checklist = store.checklist_get("cl")
        assert checklist is not None
        assert store.checklist_graph_ref_id(checklist["id"]) is None
        resp = handler.link(
            id="cl",
            target="python:pkg.runner::target",
            mode="remove",
            rel="derived-from",
        )
        assert "no changes" in resp.body

    def test_canonical_refuses_a_dangling_module_member(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        # td777008 review (gr743290): a dotted non-root whose join rescues
        # nothing must refuse like an unregistered root — returning the
        # raw 'pkg.ghost::pkg.runner.target' spelling lets the parser drop
        # the left side and resolve the member alone, a different symbol.
        from precis.utils.link_target import canonical_python_target

        hub = Hub(store=store)
        hub.register_handler("python", PythonHandler(hub=hub, roots={"r": repo}))
        with pytest.raises(NotFound, match="no python root"):
            canonical_python_target(
                "python:pkg.ghost::pkg.runner.target", hub=hub, store=store
            )
        # The same miss still resolves on remove once the joined anchor
        # is stored (an edge outlives the index entry).
        store.ensure_python_ref("pkg.ghost.nope", alias="r", file="pkg/nope.py")
        assert (
            canonical_python_target(
                "python:pkg.ghost::nope", hub=hub, store=store, remove=True
            )
            == "python:pkg.ghost.nope"
        )
        # With no bound handler an unregistered dotted left side still
        # resolves to the joined stored anchor.
        bare_hub = Hub(store=store)
        assert (
            canonical_python_target("python:pkg.ghost::nope", hub=bare_hub)
            == "python:pkg.ghost.nope"
        )

    def test_anki_put_guard_resolves_the_module_member_spelling(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        # td777008 review (gr743290): the work-tracking guard on anki
        # create resolves link= up front — the raw 'module::member'
        # spelling failed there even though the joined anchor is stored.
        from precis.handlers.anki import AnkiHandler

        hub = Hub(store=store)
        hub.register_handler("python", PythonHandler(hub=hub, roots={"r": repo}))
        rid = store.ensure_python_ref(
            "pkg.runner.target", alias="r", file="pkg/runner.py"
        )
        resp = AnkiHandler(hub=hub).put(
            text="{{c1::queue_asked_term}} enqueues an asked term",
            link="python:pkg.runner::target",
            rel="derived-from",
        )
        m = re.search(r'"id": (\d+)', resp.body)
        assert m is not None, resp.body
        card_id = int(m.group(1))
        assert any(
            l.dst_ref_id == rid for l in store.links_for(card_id, direction="out")
        )


class TestOneAddressEveryDoor:
    """gr743290: one ``python:<module>::<member>`` address, every door."""

    ADDRESS = "python:pkg.runner::target"

    def test_list_uses_configured_dotted_alias_without_python_handler(
        self, store: Any, py_kind: None, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from precis.handlers.memory import MemoryHandler

        monkeypatch.setenv("PRECIS_PYTHON_ROOTS", f"root.a:{repo}")
        intended = store.ensure_python_ref(
            "pkg.runner.target", alias="root.a", file="pkg/runner.py"
        )
        joined = store.ensure_python_ref(
            "root.a.pkg.runner.target", alias="r", file="root/a/pkg/runner.py"
        )
        mem = MemoryHandler(hub=Hub(store=store))
        expected = store.insert_ref(kind="memory", slug=None, title="Alias target")
        unexpected = store.insert_ref(kind="memory", slug=None, title="Joined target")
        store.add_link(src_ref_id=expected.id, dst_ref_id=intended)
        store.add_link(src_ref_id=unexpected.id, dst_ref_id=joined)

        listed = mem._list_by_link(
            "python:root.a::pkg.runner.target",
            row_tag_prefixes=None,
            page_size=10,
            note="",
            offset=0,
            page=1,
            exclude_tags=None,
        )

        assert "Alias target" in listed.body
        assert "Joined target" not in listed.body

    def _memory(self, store: Any, repo: Path) -> tuple[Any, Any, Any]:
        from precis.handlers.memory import MemoryHandler

        hub = Hub(store=store)
        hub.register_handler("python", PythonHandler(hub=hub, roots={"r": repo}))
        mem = MemoryHandler(hub=hub)
        note = store.insert_ref(kind="memory", slug=None, title="the note")
        return mem, note, hub

    def test_add_remove_and_reads_share_one_symbol(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        mem, note, _hub = self._memory(store, repo)
        mem.link(id=note.id, target=self.ADDRESS, rel="derived-from")
        rid = store.python_symbol_ref_id("pkg.runner.target")
        assert rid is not None
        assert [l.dst_ref_id for l in store.links_for(note.id, direction="out")] == [
            rid
        ]
        # Dry-run put parses the same spelling and mints nothing new.
        dry = mem.put(
            text="x", title="t", link=self.ADDRESS, rel="derived-from", dry_run=True
        )
        assert dry.body
        assert store.python_symbol_ref_id("pkg.runner.target") == rid
        # List and count reads find the edge by the same address.
        listed = mem._list_by_link(
            self.ADDRESS,
            row_tag_prefixes=None,
            page_size=10,
            note="",
            offset=0,
            page=1,
            exclude_tags=None,
        )
        assert f"me{note.id}" in listed.body
        counted = mem.search(link=self.ADDRESS, view="count")
        assert "1" in counted.body
        mem.link(id=note.id, target=self.ADDRESS, mode="remove")
        assert not store.links_for(note.id, direction="out")
        assert store.python_symbol_ref_id("pkg.runner.target") == rid

    def test_reads_refuse_a_dangling_module_member(
        self, store: Any, py_kind: None, repo: Path
    ) -> None:
        # td777008 review (gr743290): with only the right-hand anchor
        # stored, 'python:pkg.ghost::pkg.runner.target' must refuse on the
        # list and count reads too — dropping the left side would report
        # the edges of a different symbol.
        mem, _note, _hub = self._memory(store, repo)
        store.ensure_python_ref("pkg.runner.target", alias="r", file="pkg/runner.py")
        for read in (
            lambda: mem._list_by_link(
                "python:pkg.ghost::pkg.runner.target",
                row_tag_prefixes=None,
                page_size=10,
                note="",
                offset=0,
                page=1,
                exclude_tags=None,
            ),
            lambda: mem.search(
                link="python:pkg.ghost::pkg.runner.target", view="count"
            ),
        ):
            with pytest.raises(NotFound, match="no python root"):
                read()

    def test_reads_refuse_a_configured_root_with_a_missing_checkout(
        self,
        store: Any,
        py_kind: None,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # td777008 review (gr743290): PRECIS_PYTHON_ROOTS names root.a but
        # its checkout is gone, so the parser drops it from the live roots.
        # The list and count reads must refuse — reading the dotted left
        # side as a module path would report the joined anchor's edges.
        from precis.handlers.memory import MemoryHandler

        missing = tmp_path / "gone"
        monkeypatch.setenv("PRECIS_PYTHON_ROOTS", f"root.a:{missing}")
        intended = store.ensure_python_ref(
            "pkg.runner.target", alias="r", file="pkg/runner.py"
        )
        joined = store.ensure_python_ref(
            "root.a.pkg.runner.target", alias="r", file="root/a/pkg/runner.py"
        )
        mem = MemoryHandler(hub=Hub(store=store))
        note = store.insert_ref(kind="memory", slug=None, title="the note")
        store.add_link(src_ref_id=note.id, dst_ref_id=intended)
        store.add_link(src_ref_id=note.id, dst_ref_id=joined)

        for read in (
            lambda: mem._list_by_link(
                "python:root.a::pkg.runner.target",
                row_tag_prefixes=None,
                page_size=10,
                note="",
                offset=0,
                page=1,
                exclude_tags=None,
            ),
            lambda: mem.search(link="python:root.a::pkg.runner.target", view="count"),
        ):
            with pytest.raises(NotFound, match="configured but its checkout"):
                read()
        assert {l.dst_ref_id for l in store.links_for(note.id, direction="out")} == {
            intended,
            joined,
        }

    def test_remove_refuses_a_configured_root_with_a_missing_checkout(
        self,
        store: Any,
        py_kind: None,
        repo: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # td777008 review (gr743290): the same missing checkout with a
        # python handler bound — the remove door's stored-anchor probe
        # would pick the joined anchor. Refuse before the join and leave
        # both edges in place.
        from precis.handlers.memory import MemoryHandler

        missing = tmp_path / "gone"
        monkeypatch.setenv("PRECIS_PYTHON_ROOTS", f"root.a:{missing}")
        hub = Hub(store=store)
        hub.register_handler("python", PythonHandler(hub=hub, roots={"r": repo}))
        mem = MemoryHandler(hub=hub)
        note = store.insert_ref(kind="memory", slug=None, title="the note")
        intended = store.ensure_python_ref(
            "pkg.runner.target", alias="r", file="pkg/runner.py"
        )
        joined = store.ensure_python_ref(
            "root.a.pkg.runner.target", alias="r", file="root/a/pkg/runner.py"
        )
        store.add_link(src_ref_id=note.id, dst_ref_id=intended)
        store.add_link(src_ref_id=note.id, dst_ref_id=joined)

        with pytest.raises(NotFound, match="configured but its checkout"):
            mem.link(
                id=note.id,
                target="python:root.a::pkg.runner.target",
                mode="remove",
            )
        assert {l.dst_ref_id for l in store.links_for(note.id, direction="out")} == {
            intended,
            joined,
        }

    def test_reads_refuse_a_boot_supplied_root_with_a_missing_checkout(
        self,
        store: Any,
        py_kind: None,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # td777008 review (gr743290): the roots setting arrives as an
        # explicit boot(python_roots=...) argument — the process env names
        # nothing — and the dotted alias's checkout is gone, so boot drops
        # the python handler. The list and count reads must refuse from
        # the boot setting: re-reading the process config would miss the
        # alias and report the joined anchor's edges.
        from precis.dispatch import boot

        monkeypatch.delenv("PRECIS_PYTHON_ROOTS", raising=False)
        missing = tmp_path / "gone"
        hub = boot(store=store, python_roots=f"root.a:{missing}", boot_writes=False)
        assert "python" not in hub.handlers
        intended = store.ensure_python_ref(
            "pkg.runner.target", alias="r", file="pkg/runner.py"
        )
        joined = store.ensure_python_ref(
            "root.a.pkg.runner.target", alias="r", file="root/a/pkg/runner.py"
        )
        mem = hub.handlers["memory"]
        note = store.insert_ref(kind="memory", slug=None, title="the note")
        store.add_link(src_ref_id=note.id, dst_ref_id=intended)
        store.add_link(src_ref_id=note.id, dst_ref_id=joined)

        for read in (
            lambda: mem._list_by_link(
                "python:root.a::pkg.runner.target",
                row_tag_prefixes=None,
                page_size=10,
                note="",
                offset=0,
                page=1,
                exclude_tags=None,
            ),
            lambda: mem.search(link="python:root.a::pkg.runner.target", view="count"),
        ):
            with pytest.raises(NotFound, match="not live on this hub"):
                read()
        assert {l.dst_ref_id for l in store.links_for(note.id, direction="out")} == {
            intended,
            joined,
        }

    def test_reads_refuse_a_root_checkout_that_appears_after_boot(
        self,
        store: Any,
        py_kind: None,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # td777008 review (gr743290): the hub booted while root.a's checkout
        # was missing, so it registered no python root. The checkout
        # appearing on disk later must not resurrect the alias — the booted
        # hub's registration state is authoritative, and list/count reads
        # would otherwise report the right-hand symbol's edges under a root
        # the hub never had.
        from precis.dispatch import boot

        monkeypatch.delenv("PRECIS_PYTHON_ROOTS", raising=False)
        late = tmp_path / "appears_late"
        hub = boot(store=store, python_roots=f"root.a:{late}", boot_writes=False)
        assert "python" not in hub.handlers
        late.mkdir()
        intended = store.ensure_python_ref(
            "pkg.runner.target", alias="r", file="pkg/runner.py"
        )
        mem = hub.handlers["memory"]
        note = store.insert_ref(kind="memory", slug=None, title="the note")
        store.add_link(src_ref_id=note.id, dst_ref_id=intended)

        for read in (
            lambda: mem._list_by_link(
                "python:root.a::pkg.runner.target",
                row_tag_prefixes=None,
                page_size=10,
                note="",
                offset=0,
                page=1,
                exclude_tags=None,
            ),
            lambda: mem.search(link="python:root.a::pkg.runner.target", view="count"),
        ):
            with pytest.raises(NotFound, match="not live on this hub"):
                read()
        assert {l.dst_ref_id for l in store.links_for(note.id, direction="out")} == {
            intended
        }

    def test_remove_refuses_a_boot_supplied_root_with_a_missing_checkout(
        self,
        store: Any,
        py_kind: None,
        repo: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # td777008 review (gr743290): explicit boot(python_roots=...) with a
        # valid root and a dotted alias whose checkout is gone — the handler
        # binds with only the valid root, so the remove door's stored-anchor
        # probe would pick the joined anchor. Refuse from the boot setting
        # and leave both edges in place.
        from precis.dispatch import boot

        monkeypatch.delenv("PRECIS_PYTHON_ROOTS", raising=False)
        missing = tmp_path / "gone"
        hub = boot(
            store=store,
            python_roots=f"r:{repo},root.a:{missing}",
            boot_writes=False,
        )
        assert set(hub.handlers["python"].roots) == {"r"}
        mem = hub.handlers["memory"]
        note = store.insert_ref(kind="memory", slug=None, title="the note")
        intended = store.ensure_python_ref(
            "pkg.runner.target", alias="r", file="pkg/runner.py"
        )
        joined = store.ensure_python_ref(
            "root.a.pkg.runner.target", alias="r", file="root/a/pkg/runner.py"
        )
        store.add_link(src_ref_id=note.id, dst_ref_id=intended)
        store.add_link(src_ref_id=note.id, dst_ref_id=joined)

        with pytest.raises(NotFound, match="configured but its checkout"):
            mem.link(
                id=note.id,
                target="python:root.a::pkg.runner.target",
                mode="remove",
            )
        assert {l.dst_ref_id for l in store.links_for(note.id, direction="out")} == {
            intended,
            joined,
        }

    def test_list_uses_a_boot_supplied_dotted_alias(
        self,
        store: Any,
        py_kind: None,
        repo: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # td777008 review (gr743290): the positive side — an explicit
        # boot(python_roots=...) carrying a valid dotted alias registers it
        # without any process env, and a target naming that alias acts on
        # the right-hand qualname, never the joined anchor.
        from precis.dispatch import boot

        monkeypatch.delenv("PRECIS_PYTHON_ROOTS", raising=False)
        hub = boot(store=store, python_roots=f"root.a:{repo}", boot_writes=False)
        intended = store.ensure_python_ref(
            "pkg.runner.target", alias="root.a", file="pkg/runner.py"
        )
        joined = store.ensure_python_ref(
            "root.a.pkg.runner.target", alias="r", file="root/a/pkg/runner.py"
        )
        mem = hub.handlers["memory"]
        expected = store.insert_ref(kind="memory", slug=None, title="Alias target")
        unexpected = store.insert_ref(kind="memory", slug=None, title="Joined target")
        store.add_link(src_ref_id=expected.id, dst_ref_id=intended)
        store.add_link(src_ref_id=unexpected.id, dst_ref_id=joined)

        listed = mem._list_by_link(
            "python:root.a::pkg.runner.target",
            row_tag_prefixes=None,
            page_size=10,
            note="",
            offset=0,
            page=1,
            exclude_tags=None,
        )

        assert "Alias target" in listed.body
        assert "Joined target" not in listed.body
        counted = mem.search(link="python:root.a::pkg.runner.target", view="count")
        assert "1" in counted.body

    def test_reads_use_boot_none_over_environment(
        self,
        store: Any,
        py_kind: None,
        repo: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from precis.dispatch import boot

        monkeypatch.setenv("PRECIS_PYTHON_ROOTS", f"root.a:{repo}")
        hub = boot(store=store, python_roots=None, boot_writes=False)
        assert "python" not in hub.handlers
        right = store.ensure_python_ref(
            "pkg.runner.target", alias="r", file="pkg/runner.py"
        )
        joined = store.ensure_python_ref(
            "root.a.pkg.runner.target", alias="r", file="root/a/pkg/runner.py"
        )
        joined_note = store.insert_ref(kind="memory", slug=None, title="Joined target")
        store.add_link(src_ref_id=joined_note.id, dst_ref_id=joined)
        for title in ("First alias target", "Second alias target"):
            note = store.insert_ref(kind="memory", slug=None, title=title)
            store.add_link(src_ref_id=note.id, dst_ref_id=right)

        mem = hub.handlers["memory"]
        target = "python:root.a::pkg.runner.target"
        listed = mem._list_by_link(
            target,
            row_tag_prefixes=None,
            page_size=10,
            note="",
            offset=0,
            page=1,
            exclude_tags=None,
        )
        assert "Joined target" in listed.body
        assert "alias target" not in listed.body
        assert (
            mem.search(link=target, view="count").body
            == mem.search(link="python:root.a.pkg.runner.target", view="count").body
        )
