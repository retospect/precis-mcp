"""Portable Python addresses and copied-layout navigation need no content rows."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock
from typing import cast

import pytest

from precis.dispatch import Hub, _construct_handler, boot
from precis.errors import BadInput, NotFound, Unsupported
from precis.handlers.python import PythonHandler, parse_python_roots
from precis.kind_gate import gate
from precis.python_index import (
    ModuleIndex,
    RepoCache,
    RepoIndex,
    Symbol,
    index_module_bytes,
)
from precis.python_index import address as python_address
from precis.python_index.address import (
    _parse_id,
    format_id,
    symbol_hash,
    symbol_id,
    symbol_snippet,
)
from precis.runtime import PrecisConfig, PrecisRuntime
from precis.store import Store
from precis.utils.link_target import mint_lazy_link_target, pending_lazy_link_target
from tests.test_python_anchor_refs import _FakeStore


def _write(root: Path, file: str, source: str) -> Path:
    path = root / file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


def _handler(roots: dict[str, Path], *, core: bool = False) -> PythonHandler:
    hub = Hub(copied_database=core)
    if core:
        # Hub.__post_init__ legitimately attaches its hint bus. Every store
        # lookup after that boundary is forbidden for these source-only reads.
        hub.store = cast(Store, _NoLegacyStore())
    handler = PythonHandler(hub=hub, roots=roots, cache=RepoCache())
    handler._register_with(hub)
    return handler


class _NoLegacyStore:
    def __init__(self) -> None:
        self.lookups: list[str] = []

    def __getattr__(self, name: str) -> object:
        self.lookups.append(name)
        raise AssertionError(f"navigation touched legacy store: {name}")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _write(root, "pkg/__init__.py", '"""Example package."""\n')
    _write(
        root,
        "pkg/mod.py",
        "def helper(value: int) -> int:\n"
        "    return value + 1\n\n"
        "def target(value: int) -> int:\n"
        "    return helper(value)\n\n"
        "class Worker:\n"
        "    def run(self, value: int) -> int:\n"
        "        return target(value)\n",
    )
    _write(
        root,
        "pkg/consumer.py",
        "from pkg.mod import target\n\ndef consume() -> int:\n    return target(2)\n",
    )
    return root


@pytest.mark.parametrize(
    "address",
    [
        "sample/pkg/mod.py",
        "sample/pkg/mod.py/target",
        "sample/pkg/mod.py/Worker",
        "sample/pkg/mod.py/Worker/run",
        "sample/pkg/__init__.py",
        "sample/pkg/mod.py/outer/inner#2",
        "sample/pkg/mod.py/target@1234abcd",
    ],
)
def test_canonical_address_components_round_trip(address: str) -> None:
    parsed = _parse_id(address)
    assert _parse_id(format_id(parsed)) == parsed
    assert format_id(parsed) == address


@pytest.mark.parametrize(
    ("qualname", "expected"),
    [
        ("pkg", "sample/pkg/__init__.py"),
        ("pkg.mod", "sample/pkg/mod.py"),
        ("pkg.mod.target", "sample/pkg/mod.py/target"),
        ("pkg.mod.Worker", "sample/pkg/mod.py/Worker"),
        ("pkg.mod.Worker.run", "sample/pkg/mod.py/Worker/run"),
    ],
)
def test_formatter_uses_file_boundary_and_local_symbols(
    repo: Path, qualname: str, expected: str
) -> None:
    handler = _handler({"sample": repo})
    idx = handler.cache.get(repo)
    sym = idx.symbol(qualname)
    assert sym is not None
    mod = idx.file(sym.file)
    assert mod is not None
    assert symbol_id("sample", sym, mod) == expected


@pytest.mark.parametrize(
    "legacy",
    ["sample/pkg/mod.py~Worker.run", "sample::pkg.mod.Worker.run"],
)
def test_legacy_symbol_inputs_render_portable_reference(
    repo: Path, legacy: str
) -> None:
    body = _handler({"sample": repo}).get(id=legacy).body
    assert "sample/pkg/mod.py/Worker/run" in body
    assert "sample::pkg.mod.Worker.run" not in body
    assert "def run(self, value: int) -> int:" in body


def test_hash_normalizes_indent_line_endings_and_trailing_space() -> None:
    first = index_module_bytes(
        b"class First:\r\n    def work(self, value):  \r\n"
        b"        return value + 1\t\r\n",
        qualname="pkg.first",
        file_relative="pkg/first.py",
    )
    second = index_module_bytes(
        b"class Outer:\n    class Inner:\n        def work(self, value):\n"
        b"            return value + 1\n",
        qualname="pkg.second",
        file_relative="pkg/second.py",
    )
    a = first.by_qualname("pkg.first.First.work")
    b = second.by_qualname("pkg.second.Outer.Inner.work")
    assert a is not None and b is not None
    expected = hashlib.sha256(
        b"def work(self, value):\n    return value + 1"
    ).hexdigest()[:8]
    assert symbol_hash(a, first) == expected
    assert symbol_hash(b, second) == expected
    assert symbol_snippet(a, first) == "def work(self, value):"


def test_hash_index_concurrent_reader_sees_only_complete_maps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = index_module_bytes(
        b"VALUE = 1\n\ndef work():\n    return VALUE\n",
        qualname="pkg.mod",
        file_relative="pkg/mod.py",
    )
    target = mod.by_qualname("pkg.mod.work")
    assert target is not None
    index = RepoIndex.build(tmp_path, [mod])
    module_digest = symbol_hash(mod.module_symbol, mod)
    target_digest = symbol_hash(target, mod)
    entered = Event()
    release = Event()
    once = Lock()
    paused = False

    def pause_second_symbol(sym: Symbol, module: ModuleIndex) -> str:
        nonlocal paused
        should_pause = False
        with once:
            if sym == target and not paused:
                paused = True
                should_pause = True
        if should_pause:
            entered.set()
            assert release.wait(timeout=5), "hash builder was not released"
        return symbol_hash(sym, module)

    monkeypatch.setattr(python_address, "symbol_hash", pause_second_symbol)
    with ThreadPoolExecutor(max_workers=2) as pool:
        building = pool.submit(index.by_hash, module_digest)
        try:
            assert entered.wait(timeout=3), (
                "hash builder never reached its second symbol"
            )
            reading = pool.submit(index.by_hash, target_digest)
            assert reading.result(timeout=3) == [target]
        finally:
            release.set()
        assert building.result(timeout=3) == [mod.module_symbol]


def test_snippet_selects_declaration_and_stays_short() -> None:
    source = (
        "@decorate\n"
        "async def work(" + ", ".join(f"argument_{i}=None" for i in range(12)) + "):\n"
        "    return 7\n"
    )
    mod = index_module_bytes(source.encode("utf-8"), qualname="pkg.mod")
    sym = mod.by_qualname("pkg.mod.work")
    assert sym is not None
    snippet = symbol_snippet(sym, mod)
    assert snippet.startswith("async def work(")
    assert len(snippet) <= 80
    assert "decorate" not in snippet


def _recorded_reference(handler: PythonHandler, root: Path) -> tuple[str, str]:
    idx = handler.cache.get(root)
    sym = idx.symbol("pkg.mod.target")
    assert sym is not None
    mod = idx.file(sym.file)
    assert mod is not None
    return "sample/pkg/mod.py/target@" + symbol_hash(sym, mod), symbol_snippet(sym, mod)


def test_reference_equal_hash_answers_without_change_notice(repo: Path) -> None:
    handler = _handler({"sample": repo})
    address, snippet = _recorded_reference(handler, repo)
    body = handler.get(id=address, snippet=snippet).body
    assert address in body
    assert "changed since" not in body
    assert "moved to" not in body


def test_reference_reports_changed_body(repo: Path) -> None:
    handler = _handler({"sample": repo})
    address, snippet = _recorded_reference(handler, repo)
    _write(
        repo, "pkg/mod.py", "def target(value: int) -> int:\n    return value * 10\n"
    )
    body = handler.get(id=address, snippet=snippet, view="source").body
    assert "changed since " + address.rsplit("@", 1)[1] in body
    assert "return value * 10" in body


def test_hash_refinds_symbol_moved_to_another_file(repo: Path) -> None:
    handler = _handler({"sample": repo})
    address, _ = _recorded_reference(handler, repo)
    (repo / "pkg/mod.py").unlink()
    _write(
        repo,
        "pkg/moved.py",
        "def target(value: int) -> int:\n    return helper(value)\n",
    )
    body = handler.get(id=address, view="source").body
    assert "moved to sample/pkg/moved.py/target" in body
    assert "return helper(value)" in body


def test_hash_refinds_symbol_in_another_enabled_repo(
    repo: Path, tmp_path: Path
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    handler = _handler({"sample": repo, "other": other})
    address, _ = _recorded_reference(handler, repo)
    (repo / "pkg/mod.py").unlink()
    _write(
        other,
        "library.py",
        "def target(value: int) -> int:\n    return helper(value)\n",
    )
    body = handler.get(id=address).body
    assert "moved to other/library.py/target" in body


@pytest.mark.parametrize("door", ["get", "eye"])
def test_hash_refinds_after_original_repo_alias_is_no_longer_enabled(
    repo: Path, door: str
) -> None:
    original = _handler({"sample": repo})
    address, _ = _recorded_reference(original, repo)
    changed_alias = _handler({"renamed": repo})
    body = (
        changed_alias.get(id=address)
        if door == "get"
        else changed_alias.eye(id=address, extent="fisheye")
    ).body
    assert "moved to renamed/pkg/mod.py/target" in body


def test_snippet_refinds_rename_with_same_signature_and_body(repo: Path) -> None:
    handler = _handler({"sample": repo})
    address, snippet = _recorded_reference(handler, repo)
    _write(
        repo,
        "pkg/mod.py",
        "def renamed(value: int) -> int:\n    return helper(value)\n",
    )
    body = handler.get(id=address, snippet=snippet).body
    assert "moved to sample/pkg/mod.py/renamed" in body
    assert "def renamed(value: int) -> int:" in body


def test_snippet_can_refind_without_hash(repo: Path) -> None:
    handler = _handler({"sample": repo})
    address, snippet = _recorded_reference(handler, repo)
    _write(
        repo,
        "pkg/mod.py",
        "def renamed(value: int) -> int:\n    return helper(value)\n",
    )
    body = handler.get(id=address.rsplit("@", 1)[0], snippet=snippet).body
    assert "moved to sample/pkg/mod.py/renamed" in body


def test_moved_module_snippet_recovery_preserves_module_target(repo: Path) -> None:
    old = _write(repo, "pkg/old.py", "VALUE = 1\n\ndef f():\n    return VALUE\n")
    handler = _handler({"sample": repo})
    mod = handler.cache.get(repo).file("pkg/old.py")
    assert mod is not None
    address = "sample/pkg/old.py@" + symbol_hash(mod.module_symbol, mod)
    snippet = symbol_snippet(mod.module_symbol, mod)
    assert snippet == "def f():"
    old.unlink()
    _write(repo, "pkg/new.py", "VALUE = 2\n\ndef f():\n    return VALUE\n")
    body = handler.get(id=address, snippet=snippet).body
    assert "moved to sample/pkg/new.py\n" in body
    assert "FUNCTIONS" in body


def test_exact_snippet_precedes_declared_name_fallback(repo: Path) -> None:
    handler = _handler({"sample": repo})
    address, snippet = _recorded_reference(handler, repo)
    (repo / "pkg/mod.py").unlink()
    _write(
        repo, "pkg/moved.py", "def target(value: int) -> int:\n    return value * 10\n"
    )
    _write(
        repo,
        "pkg/other.py",
        "def alternate(value: int) -> int:\n    return value * 20\n",
    )
    body = handler.get(id=address, snippet=snippet, view="source").body
    assert "moved to sample/pkg/moved.py/target" in body
    assert "return value * 10" in body


def test_ambiguous_snippet_returns_candidates_instead_of_choosing(repo: Path) -> None:
    handler = _handler({"sample": repo})
    address, snippet = _recorded_reference(handler, repo)
    _write(
        repo,
        "pkg/mod.py",
        "def first(value: int) -> int:\n    return helper(value)\n\n"
        "def second(value: int) -> int:\n    return helper(value)\n",
    )
    with pytest.raises(BadInput) as caught:
        handler.get(id=address, snippet=snippet)
    assert caught.value.options is not None
    assert set(caught.value.options) == {
        "sample/pkg/mod.py/first",
        "sample/pkg/mod.py/second",
    }


def test_ambiguous_hash_returns_all_symbol_candidates(repo: Path) -> None:
    handler = _handler({"sample": repo})
    address, _ = _recorded_reference(handler, repo)
    (repo / "pkg/mod.py").unlink()
    for file in ("pkg/first.py", "pkg/second.py"):
        _write(repo, file, "def target(value: int) -> int:\n    return helper(value)\n")
    with pytest.raises(BadInput) as caught:
        handler.get(id=address)
    assert caught.value.options is not None
    assert set(caught.value.options) == {
        "sample/pkg/first.py/target",
        "sample/pkg/second.py/target",
    }


def test_missing_reference_suggests_search(repo: Path) -> None:
    handler = _handler({"sample": repo})
    with pytest.raises(NotFound) as caught:
        handler.get(id="sample/pkg/gone.py/missing@00000000")
    assert caught.value.next is not None
    assert "search" in str(caught.value)


def test_eye_accepts_reference_and_refinds_move(repo: Path) -> None:
    handler = _handler({"sample": repo})
    address, snippet = _recorded_reference(handler, repo)
    (repo / "pkg/mod.py").unlink()
    _write(
        repo,
        "pkg/moved.py",
        "def target(value: int) -> int:\n    return helper(value)\n",
    )
    body = handler.eye(id=address, snippet=snippet, extent="fisheye").body
    assert "moved to sample/pkg/moved.py/target" in body


def test_source_preserves_literal_legacy_ids(repo: Path) -> None:
    source = 'def literal():\n    return "sample::pkg.mod.target"\n'
    _write(repo, "pkg/literal.py", source)
    body = (
        _handler({"sample": repo}).get(id="sample/pkg/literal.py", view="source").body
    )
    assert source.strip() in body


def test_symbol_source_view_renders_hash_and_snippet(repo: Path) -> None:
    handler = _handler({"sample": repo})
    address, snippet = _recorded_reference(handler, repo)
    body = handler.get(id="sample/pkg/mod.py/target", view="source").body
    assert address in body
    assert snippet in body
    assert "return helper(value)" in body


def test_python_spec_and_construction_pass_copied_database_gate(repo: Path) -> None:
    assert PythonHandler.spec.uses_legacy_content is False
    verdict = gate(PythonHandler.spec, disabled=frozenset(), copied_database=True)
    assert verdict.loaded
    hub = Hub(copied_database=True)
    handler = _construct_handler(PythonHandler, hub=hub, roots={"sample": repo})
    handler._register_with(hub)
    assert hub.get("python", "get") is not None


@pytest.mark.parametrize(
    ("ident", "view", "extra"),
    [
        ("sample/pkg/mod.py", "outline", {}),
        ("sample/pkg/mod.py/target", "source", {}),
        ("sample/pkg/mod.py/target", "callers", {}),
        ("sample/pkg/mod.py", "importers", {}),
        ("sample/pkg/consumer.py", "imports", {}),
        ("sample/pkg/mod.py/target", "tests", {}),
        ("sample/pkg/mod.py/target", "impact", {}),
        ("sample/pkg/mod.py/target", "params", {}),
        ("sample", "callgraph", {"entry": "pkg.mod:target"}),
        ("sample", "toc", {}),
    ],
)
def test_core_read_views_never_touch_legacy_store(
    repo: Path, ident: str, view: str, extra: dict[str, str]
) -> None:
    handler = _handler({"sample": repo}, core=True)
    body = handler.get(id=ident, view=view, **extra).body
    assert body.count("note anchors: not on core yet") == 1
    assert "notes citing this symbol" not in body


def test_core_eye_search_and_root_listing_never_touch_legacy_store(repo: Path) -> None:
    handler = _handler({"sample": repo}, core=True)
    for response in (
        handler.eye(id="sample/pkg/mod.py/target", extent="fisheye+2hop"),
        handler.search(q="target", mode="lexical"),
        handler.get(),
    ):
        assert response.body.count("note anchors: not on core yet") == 1
        assert "notes citing this symbol" not in response.body


@pytest.mark.parametrize("door", ["get", "eye", "search"])
def test_copied_runtime_dispatch_serves_python_without_legacy_store_access(
    repo: Path, door: str
) -> None:
    handler = _handler({"sample": repo}, core=True)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=handler.hub)
    if door == "search":
        body, failed = runtime.dispatch_with_status(
            "search", {"kind": "python", "q": "target", "mode": "lexical"}
        )
    else:
        body, failed = runtime.dispatch_with_status(
            "get",
            {
                "kind": "python",
                "id": "sample/pkg/mod.py/target",
                **({"extent": "fisheye+1hop"} if door == "eye" else {}),
            },
        )
    assert not failed, body
    assert "sample/pkg/mod.py/target" in body
    assert body.count("note anchors: not on core yet") == 1
    if door == "eye":
        assert "eye on sample/pkg/mod.py/target" in body
        assert "fisheye+1hop" in body


@pytest.mark.parametrize("door", ["get", "eye", "search"])
def test_copied_runtime_rejects_unknown_python_arguments_before_store_access(
    repo: Path, door: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis import tool_ledger

    # Tool-call diagnostics legitimately borrow the pool for tool_calls.
    # Isolate that separate write while forbidding every content store lookup.
    monkeypatch.setattr(tool_ledger, "record_call", lambda store, rec: None)
    handler = _handler({"sample": repo}, core=True)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=handler.hub)
    if door == "search":
        body, failed = runtime.dispatch_with_status(
            "search",
            {"kind": "python", "q": "target", "mode": "lexical", "bogus": "value"},
        )
    else:
        body, failed = runtime.dispatch_with_status(
            "get",
            {
                "kind": "python",
                "id": "sample/pkg/mod.py/target",
                "bogus": "value",
                **({"extent": "fisheye+1hop"} if door == "eye" else {}),
            },
        )
    assert failed, body
    assert "[error:BadInput]" in body
    assert "bogus" in body
    assert "navigation touched legacy store" not in body
    assert cast(_NoLegacyStore, handler.hub.store).lookups == []


def test_core_anchor_writes_refuse_before_legacy_store_access(repo: Path) -> None:
    handler = _handler({"sample": repo}, core=True)
    with pytest.raises(Unsupported, match="core"):
        handler.put(id="sample/pkg/mod.py~L1-L2", mode="anchor")
    with pytest.raises(Unsupported, match="core"):
        handler.link(id="sample::pkg.mod.target", target="memory:me1")
    with pytest.raises(Unsupported, match="core"):
        handler.get(id="an1")


@pytest.mark.parametrize("mint", [False, True])
def test_core_lazy_note_targets_refuse_before_store_access(
    repo: Path, mint: bool
) -> None:
    handler = _handler({"sample": repo}, core=True)
    fn = mint_lazy_link_target if mint else pending_lazy_link_target
    with pytest.raises(Unsupported, match="core"):
        fn("python:sample::pkg.mod.target", store=handler.hub.store, hub=handler.hub)


def test_repository_directory_discovers_only_immediate_git_checkouts(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "repos"
    alpha = directory / "alpha"
    beta = directory / "beta"
    nested = directory / "container" / "nested"
    (alpha / ".git").mkdir(parents=True)
    beta.mkdir()
    (beta / ".git").write_text("gitdir: ../metadata\n", encoding="utf-8")
    (nested / ".git").mkdir(parents=True)
    assert parse_python_roots(None, repos_dir=str(directory)) == {
        "alpha": alpha.resolve(),
        "beta": beta.resolve(),
    }


def test_explicit_alias_wins_over_discovered_directory_name(tmp_path: Path) -> None:
    directory = tmp_path / "repos"
    (directory / "alpha" / ".git").mkdir(parents=True)
    explicit = tmp_path / "selected"
    explicit.mkdir()
    assert parse_python_roots(f"alpha:{explicit}", repos_dir=str(directory)) == {
        "alpha": explicit.resolve()
    }


def test_directory_env_alone_enables_python_and_toc_stays_lazy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "repos"
    for name in ("alpha", "beta"):
        root = directory / name
        (root / ".git").mkdir(parents=True)
        _write(root, "module.py", "def found():\n    return 1\n")
    monkeypatch.setenv("PRECIS_PYTHON_REPOS_DIR", str(directory))
    hub = boot(python_roots=None)
    handler = hub.handler_for("python")
    assert isinstance(handler, PythonHandler)
    assert set(handler.roots) == {"alpha", "beta"}
    assert handler.cache.known_roots() == []
    body = handler.get(view="toc").body
    assert "alpha" in body and "beta" in body
    assert handler.cache.known_roots() == []


def test_name_search_finds_symbols_in_every_enabled_repo(tmp_path: Path) -> None:
    roots: dict[str, Path] = {}
    for name in ("alpha", "beta"):
        root = tmp_path / name
        _write(root, "module.py", f"def found():\n    return {len(name)}\n")
        roots[name] = root
    body = _handler(roots).search(q="found", mode="lexical").body
    assert "alpha/module.py/found" in body
    assert "beta/module.py/found" in body


def test_imported_symbol_get_follows_enabled_dependency_repo(tmp_path: Path) -> None:
    app = tmp_path / "app"
    library = tmp_path / "library"
    _write(app, "app/__init__.py", "")
    _write(app, "app/consumer.py", "from library.code import foreign\n")
    _write(library, "library/__init__.py", "")
    _write(library, "library/code.py", "def foreign(value):\n    return value * 7\n")
    handler = _handler({"application": app, "dependency": library})
    body = handler.get(id="application::app.consumer.foreign", view="source").body
    assert "dependency/library/code.py/foreign" in body
    assert "return value * 7" in body


def test_same_repo_imported_binding_keeps_not_found_with_target_hint(
    repo: Path,
) -> None:
    handler = _handler({"sample": repo})
    with pytest.raises(NotFound) as caught:
        handler.get(id="sample::pkg.consumer.target")
    assert "sample/pkg/mod.py/target" in str(caught.value)


def test_legacy_lazy_target_accepts_canonical_symbol_id(repo: Path) -> None:
    handler = _handler({"sample": repo})
    fake = _FakeStore()
    mint_lazy_link_target(
        "python:sample/pkg/mod.py/target", store=cast(Store, fake), hub=handler.hub
    )
    assert fake.minted == [("pkg.mod.target", "sample", "pkg/mod.py")]


def test_legacy_link_accepts_canonical_symbol_id(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.utils import link_tag_ops

    handler = _handler({"sample": repo})
    fake = _FakeStore()
    handler.hub.store = cast(Store, fake)
    # Generic edge mutation is covered by its own tests. This boundary pins
    # the source anchor's validated identity before the shared link writer.
    monkeypatch.setattr(link_tag_ops, "apply_link_ops", lambda *a, **kw: (1, 0, []))
    handler.link(id="sample/pkg/mod.py/target", target="memory:me1")
    assert fake.minted == [("pkg.mod.target", "sample", "pkg/mod.py")]


def test_canonical_symbol_scope_restricts_search_to_symbol_subtree(repo: Path) -> None:
    handler = _handler({"sample": repo})
    body = handler.search(
        q="Worker", mode="lexical", scope="sample/pkg/mod.py/Worker"
    ).body
    assert "sample/pkg/mod.py/Worker" in body
    assert "sample/pkg/mod.py/Worker/run" in body
    assert "sample/pkg/mod.py/helper@" not in body
    assert "sample/pkg/mod.py/target@" not in body
