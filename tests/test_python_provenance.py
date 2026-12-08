"""Read provenance fixtures: exact indexed bytes, explicit limits, isolated roots."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput, NotFound
from precis.handlers import _python_provenance as provenance
from precis.handlers.python import PythonHandler
from precis.python_index import RepoCache
from precis.python_index import cache as cache_mod
from precis.python_index.indexer import index_module
from precis.python_index.types import RepoIndex


def _handler(root: Path, **others: Path) -> PythonHandler:
    return PythonHandler(hub=Hub(), roots={"r": root, **others})


def _source(root: Path, text: str = "def hello(): return 1\n") -> Path:
    path = root / "m.py"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("verb", ["get", "search", "search-no-hits"])
@pytest.mark.parametrize("empty", [False, True], ids=["with-python", "empty-root"])
def test_reads_warn_once_when_no_worktree_is_registered(
    tmp_path: Path, verb: str, empty: bool
) -> None:
    if not empty:
        _source(tmp_path)
    handler = _handler(tmp_path)
    if verb == "get":
        body = handler.get(id="r").body
    else:
        body = handler.search(
            q="hello" if verb == "search" else "never_present",
            mode="lexical",
            scope="r",
        ).body
    note = "note: your worktree is not indexed by this server; grep uncommitted code."
    assert body.count(note) == 1
    assert "checkout: r@" in body
    assert body.index("checkout:") < body.index(note) < body.index("Python content:")
    if empty:
        assert "corpus EMPTY" in body


@pytest.mark.parametrize("alias,notes", [("main", 1), ("wt-task", 0)])
def test_fisheye_get_warns_without_a_matching_worktree(
    tmp_path: Path, alias: str, notes: int
) -> None:
    _source(tmp_path)
    handler = PythonHandler(hub=Hub(), roots={alias: tmp_path})
    body = handler.eye(id=f"{alias}::m.hello", extent="fisheye").body
    assert f"checkout: {alias}@" in body
    assert body.count(provenance.WORKTREE_NOTE) == notes


@pytest.mark.parametrize("verb", ["get", "get-args", "search"])
def test_expected_root_mismatch_keeps_refusal_without_worktree_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    _source(tmp_path)
    handler = _handler(tmp_path)

    def forbidden(root: Path) -> RepoIndex:
        raise AssertionError("a root mismatch must not build an index")

    monkeypatch.setattr(handler.cache, "get", forbidden)
    expected = str(tmp_path / "unregistered")
    with pytest.raises(BadInput, match="root mismatch") as caught:
        if verb == "get-args":
            handler.get(id="r", args={"expected_root": expected})
        elif verb == "get":
            handler.get(id="r", expected_root=expected)
        else:
            handler.search(q="hello", scope="r", expected_root=expected)
    assert provenance.WORKTREE_NOTE not in caught.value.cause
    assert "expected_root grants no access or registration" in str(caught.value.next)
    assert 'get {"path": "python/get", "id": "r"} without expected_root' in str(
        caught.value.next
    )
    assert "Read/`rg` (Bash) in your own tree" in str(caught.value.next)
    assert list(handler.roots) == ["r"] and handler.cache.known_roots() == []


@pytest.mark.parametrize("verb", ["get", "search"])
@pytest.mark.parametrize("key", ["cwd", "tree"])
def test_dispatch_rejects_caller_context_in_args(
    tmp_path: Path, verb: str, key: str
) -> None:
    from precis.config import PrecisConfig
    from precis.runtime import PrecisRuntime

    _source(tmp_path)
    hub = Hub()
    handler = PythonHandler(hub=hub, roots={"r": tmp_path})
    handler._register_with(hub)
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    target: dict[str, Any] = (
        {"id": "r::m.hello"}
        if verb == "get"
        else {"q": "hello", "scope": "r", "mode": "lexical"}
    )
    body, is_error = runtime.dispatch_with_status(
        verb, {"kind": "python", **target, "__extras__": {key: "wt-unseen"}}
    )
    assert is_error, body
    assert "[error:BadInput]" in body
    assert key in body
    assert provenance.WORKTREE_NOTE not in body


def test_raw_crlf_digest_and_same_snapshot_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "m.py"
    raw = b"def hello():\r\n    return 1\r\n"
    path.write_bytes(raw)
    handler = _handler(tmp_path)
    snapshot = handler.cache.get(tmp_path)
    mod = snapshot.file("m.py")
    assert mod is not None
    assert mod.bytes_sha256 == hashlib.sha256(raw).hexdigest()
    assert mod.sha256 == hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()
    assert mod.sha256 != mod.bytes_sha256
    # Simulate a concurrent disk change after indexing but before rendering.
    monkeypatch.setattr(handler.cache, "get", lambda root: snapshot)
    path.write_text("def other(): return 2\n", encoding="utf-8")
    for id in ("r/m.py", "r/m.py~L1-L2", "r::m.hello"):
        body = handler.get(id=id, view="source").body
        assert "return 1" in body and "return 2" not in body
        assert f"file m.py {mod.bytes_sha256[:8]}" in body
    assert "corpus " in handler.search(q="hello", scope="r").body
    detail = handler.get(id="r/m.py", view="provenance").body
    assert f"Indexed file: 'm.py'; bytes_sha256={mod.bytes_sha256}" in detail


def test_inventory_no_index_and_deleted_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    handler = _handler(root)

    def forbidden(root: Path) -> RepoIndex:
        raise AssertionError("inventory must not index")

    monkeypatch.setattr(handler.cache, "get", forbidden)
    inventory = handler.get().body
    assert "corpus not indexed by this call" in inventory
    assert inventory.count(provenance.WORKTREE_NOTE) == 1
    assert handler.cache.known_roots() == []
    root.rmdir()
    assert "root UNAVAILABLE" in handler.get().body
    assert "available=False" in handler.get(view="provenance").body
    monkeypatch.undo()
    with pytest.raises(NotFound, match="unavailable.*freshness unknown"):
        handler.get(id="r")


def test_root_guard_before_index_and_no_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = _handler(tmp_path)

    def forbidden(root: Path) -> RepoIndex:
        raise AssertionError("mismatch must be rejected before indexing")

    monkeypatch.setattr(handler.cache, "get", forbidden)
    for call in (
        lambda: handler.get(id="r", expected_root=str(tmp_path / "unregistered")),
        lambda: handler.search(
            q="hello", scope="r/m.py", expected_root=str(tmp_path / "other")
        ),
    ):
        with pytest.raises(BadInput, match="root mismatch"):
            call()
    for call in (
        lambda: handler.get(expected_root=str(tmp_path)),
        lambda: handler.search(q="hello", expected_root=str(tmp_path)),
    ):
        with pytest.raises(BadInput, match="explicit alias"):
            call()
    assert list(handler.roots) == ["r"]
    monkeypatch.undo()
    _source(tmp_path)
    assert "checkout: r@" in handler.get(id="r", expected_root=str(tmp_path)).body
    assert "expected_root ok" in handler.get(id="r", expected_root=str(tmp_path)).body
    assert (
        "hello"
        in handler.search(q="hello", scope="r::m", expected_root=str(tmp_path)).body
    )


@pytest.mark.parametrize("view", [None, "toc", "outline", "entries", "callgraph"])
def test_views_and_no_hits_include_all_consulted_roots(
    tmp_path: Path, view: str | None
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    _source(root)
    _source(other, "def there(): pass\n")
    handler = _handler(root, other=other)
    kw = {"entry": "m:hello", "cross_repo": True} if view == "callgraph" else {}
    body = handler.get(id="r", view=view, **kw).body
    assert "checkout: r@" in body
    if view == "callgraph":
        assert "checkout: other@" in body
    body = handler.search(q="not-present-anywhere").body
    assert "checkout: r@" in body
    assert "checkout: other@" in body
    assert body.count(provenance.WORKTREE_NOTE) == 1
    detail = handler.get(id="r", view="provenance").body
    assert "Python provenance: alias='r'" in detail
    assert "reused content-not-revalidated" in detail
    assert "non-atomic tree observation" in detail


@pytest.mark.parametrize("view", ["callers", "imports", "importers"])
def test_reverse_views_provenance(tmp_path: Path, view: str) -> None:
    _source(tmp_path)
    body = (
        _handler(tmp_path)
        .get(id="r::m.hello" if view == "callers" else "r::m", view=view)
        .body
    )
    assert "checkout: r@" in body


def test_summary_is_one_line_with_drilldown(tmp_path: Path) -> None:
    _source(tmp_path)
    body = _handler(tmp_path).get(id="r::m.hello").body
    summary = [ln for ln in body.splitlines() if ln.startswith("checkout:")]
    assert len(summary) == 1
    assert (
        'details: get {"path": "python/get", "id": "r/m.py", "view": "provenance"}'
        in summary[0]
    )
    assert "0 parse errors" in summary[0] and "stat-checked" in summary[0]
    assert "Indexed file:" not in body and "Git separately observed" not in body
    assert body.index("checkout:") < body.index("Python content:")
    detail = _handler(tmp_path).get(id="r::m.hello", view="provenance").body
    for needle in (
        "Python provenance: alias='r'",
        "Indexed Python corpus:",
        "Index freshness:",
        "Indexed file: 'm.py'",
        "Git separately observed:",
    ):
        assert needle in detail
    assert "Python content:" not in detail
    # Alias drill-down lists no per-file lines; unknown targets 404.
    assert "Indexed file:" not in _handler(tmp_path).get(id="r", view="provenance").body
    with pytest.raises(NotFound):
        _handler(tmp_path).get(id="r/nope.py", view="provenance")
    with pytest.raises(NotFound):
        _handler(tmp_path).get(id="r::m.nope", view="provenance")


def test_summary_names_cold_corpus_build_then_quiet(tmp_path: Path) -> None:
    """gr525769: the first read against a root pays a full walk+parse —
    the summary line says so (and that later calls reuse it), so a
    ~17 s cold hit reads as one-time cost, not per-call latency. A
    warm call stays silent."""
    _source(tmp_path)
    handler = _handler(tmp_path)
    first = handler.get(id="r::m.hello").body
    assert "cold corpus: built in" in first
    assert "later calls reuse it" in first
    again = handler.get(id="r::m.hello").body
    assert "cold corpus" not in again


def test_summary_names_majority_refresh(tmp_path: Path) -> None:
    """A refresh that reparses most of the corpus gets its own note;
    a single-file touch below the bar stays quiet."""
    _source(tmp_path)
    (tmp_path / "n.py").write_text("def n(): pass\n", encoding="utf-8")
    (tmp_path / "o.py").write_text("def o(): pass\n", encoding="utf-8")
    handler = _handler(tmp_path)
    handler.get(id="r")
    (tmp_path / "m.py").write_text("def hello(): return 2\n", encoding="utf-8")
    (tmp_path / "n.py").write_text("def n(): return 2\n", encoding="utf-8")
    body = handler.get(id="r").body
    assert "corpus refresh: reparsed 2 files" in body
    (tmp_path / "o.py").write_text("def o(): return 2\n", encoding="utf-8")
    quiet = handler.get(id="r").body
    assert "corpus refresh" not in quiet


def test_summary_refresh_note_singular_file(tmp_path: Path) -> None:
    """One reparsed file reads 'reparsed 1 file', not 'reparsed 1 files'."""
    _source(tmp_path)
    (tmp_path / "n.py").write_text("def n(): pass\n", encoding="utf-8")
    handler = _handler(tmp_path)
    handler.get(id="r")
    (tmp_path / "m.py").write_text("def hello(): return 22\n", encoding="utf-8")
    body = handler.get(id="r").body
    assert "reparsed 1 file " in body
    assert "reparsed 1 files" not in body


@pytest.mark.parametrize(
    "extra,expected", [(0, "checked 1 file"), (1, "checked 2 files")]
)
def test_summary_names_slow_stat_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: int, expected: str
) -> None:
    """A refresh whose cost was the stat-walk, not reparsing, says
    'checked N file(s)' — pluralised like the reparsed branch — rather
    than 'reparsed 0 files'."""
    _source(tmp_path)
    for i in range(extra):
        (tmp_path / f"n{i}.py").write_text("def n(): pass\n", encoding="utf-8")
    handler = _handler(tmp_path)
    handler.get(id="r")
    monkeypatch.setattr(provenance, "_obs_seconds", lambda obs: 3.5)
    body = handler.get(id="r").body
    line = next(ln for ln in body.splitlines() if ln.startswith("checkout:"))
    assert f"corpus refresh: {expected} in 3.5 s" in line
    assert "reparsed" not in line


def test_summary_flags_non_default_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source(tmp_path)
    (tmp_path / "broken.py").write_text("def (", encoding="utf-8")
    monkeypatch.setattr(
        provenance,
        "_observe_git",
        lambda root: provenance.GitFacts(state="observed", head="a" * 40, dirty="yes"),
    )
    line = next(
        ln
        for ln in _handler(tmp_path).get(id="r").body.splitlines()
        if ln.startswith("checkout:")
    )
    assert "PARSE ERRORS 1" in line and "DIRTY (observed)" in line
    assert "aaaaaaaa" in line
    clean = provenance.GitFacts(head="b" * 40, dirty="no", state="observed")
    assert clean.summary() == "git bbbbbbbb clean (observed)"
    assert provenance.GitFacts(state="unavailable (non-Git)").summary() == (
        "git UNAVAILABLE"
    )
    assert "dirty=UNKNOWN" in provenance.GitFacts(head="c" * 40).summary()
    assert "PARTIAL" in provenance.GitFacts(state="partial observation").summary()


def test_entry_metadata_separate_from_python_corpus(tmp_path: Path) -> None:
    _source(tmp_path, "def hello(): pass\nif __name__ == '__main__': hello()\n")
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project.scripts]\nhello="m:hello"\n', encoding="utf-8")
    handler = _handler(tmp_path)
    first = handler.get(id="r", view="entries").body
    assert "Non-Python observation:" in first
    assert hashlib.sha256(pyproject.read_bytes()).hexdigest() in first
    assert "excluded from Python corpus fingerprint" in first
    corpus = provenance.corpus_fingerprint(handler.cache.get(tmp_path))
    pyproject.write_text('[project.scripts]\nchanged="m:hello"\n', encoding="utf-8")
    assert corpus == provenance.corpus_fingerprint(handler.cache.get(tmp_path))
    assert "changed" in handler.get(id="r", view="entries").body
    assert (
        "Non-Python observation:"
        in handler.get(id="r", view="callgraph", entry="changed").body
    )


def test_file_identity_replacement_with_same_size_mtime(tmp_path: Path) -> None:
    path = _source(tmp_path)
    cache = RepoCache()
    first = cache.get(tmp_path)
    st = path.stat()
    replacement = tmp_path / "replacement"
    replacement.write_text("def hello(): return 2\n", encoding="utf-8")
    os.utime(replacement, ns=(st.st_atime_ns, st.st_mtime_ns))
    replacement.replace(path)
    second = cache.get(tmp_path)
    assert first.file("m.py") is not second.file("m.py")
    mod = second.file("m.py")
    assert mod is not None and mod.source == "def hello(): return 2\n"


def test_reused_signature_explicitly_does_not_revalidate_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _source(tmp_path)
    cache = RepoCache()
    first = cache.get(tmp_path)
    signature = cache_mod._signature(path)
    actual_signature = cache_mod._signature
    monkeypatch.setattr(
        cache_mod,
        "_signature",
        lambda p: signature if p == path else actual_signature(p),
    )
    path.write_text("def hello(): return 2\n", encoding="utf-8")
    second = cache.get(tmp_path)
    assert first.file("m.py") is second.file("m.py")
    body = (
        PythonHandler(hub=Hub(), roots={"r": tmp_path}, cache=cache)
        .get(id="r/m.py", view="source")
        .body
    )
    assert "return 1" in body
    detail = PythonHandler(hub=Hub(), roots={"r": tmp_path}, cache=cache).get(
        id="r/m.py", view="provenance"
    )
    assert "content-not-revalidated" in detail.body


@pytest.mark.parametrize("recover", [True, False])
def test_bounded_read_race_never_stamps_old_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recover: bool
) -> None:
    path = _source(tmp_path)
    cache = RepoCache()
    cache.get(tmp_path)
    path.write_text("def hello(): return 2\n", encoding="utf-8")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    real_parse = cache_mod.index_module
    calls = 0

    def racing(path: Path, **kw):
        nonlocal calls
        calls += 1
        module = real_parse(path, **kw)
        if not recover or calls == 1:
            st = path.stat()
            path.write_text(f"def hello(): return {calls + 2}\n", encoding="utf-8")
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        return module

    monkeypatch.setattr(cache_mod, "index_module", racing)
    idx = cache.get(tmp_path)
    assert calls == 2
    assert idx.observation is not None
    if recover:
        mod = idx.file("m.py")
        assert mod is not None and mod.source == path.read_text(encoding="utf-8")
        assert not idx.observation.issues
    else:
        assert idx.file("m.py") is None
        assert "unstable read; omitted" in idx.observation.issues[0]


def test_unreadable_decode_and_parse_limitations(tmp_path: Path) -> None:
    _source(tmp_path)
    handler = _handler(tmp_path)
    handler.get(id="r")
    (tmp_path / "m.py").write_bytes(b"\xff")
    (tmp_path / "broken.py").write_text("def (", encoding="utf-8")
    body = handler.get(id="r", view="provenance").body
    assert "UnicodeDecodeError; omitted" in body
    assert "partial/unstable" in body
    assert "Parse-error files represented with limited symbols: 1" in body
    summary = handler.get(id="r").body
    assert "PARSE ERRORS 1" in summary and "PARTIAL WALK" in summary
    assert handler.cache.get(tmp_path).file("m.py") is None


def test_corpus_hash_framing_paths_and_unknown_digest(tmp_path: Path) -> None:
    path = _source(tmp_path)
    mod = index_module(path, qualname="m", file_relative="a\n.py")
    first = RepoIndex.build(tmp_path, [mod])
    second = RepoIndex.build(tmp_path, [replace(mod, file="a.py")])
    assert provenance.corpus_fingerprint(first) != provenance.corpus_fingerprint(second)
    assert (
        provenance.corpus_fingerprint(
            RepoIndex.build(tmp_path, [replace(mod, bytes_sha256=None)])
        )
        == "unknown"
    )


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    ).stdout.strip()


def test_two_git_worktrees_commits_dirty_untracked_and_detached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A known clean/dirty fixture must not inherit runner Git filters. The
    # separate filter tests verify explicit unknowns and nonexecution.
    config = tmp_path / "isolated.gitconfig"
    config.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "0")
    if shutil.which("git") is None:
        pytest.skip("Git not installed")
    one = tmp_path / "one"
    one.mkdir()
    _git(one, "init")
    _git(one, "config", "user.name", "Fixture")
    _git(one, "config", "user.email", "fixture@example.invalid")
    _source(one)
    _git(one, "add", "m.py")
    _git(one, "commit", "-m", "fixture one")
    head_one = _git(one, "rev-parse", "HEAD")
    two = tmp_path / "two"
    _git(one, "worktree", "add", "-b", "fixture-two", str(two))
    _source(two, "def hello(): return 2\n")
    _git(two, "commit", "-am", "fixture two")
    head_two = _git(two, "rev-parse", "HEAD")
    _git(two, "checkout", "--detach")
    _source(two, "def hello(): return 3\n")
    (two / "untracked.py").write_text("value = 4\n", encoding="utf-8")
    handler = PythonHandler(hub=Hub(), roots={"one": one, "two": two})
    first = handler.get(id="one", view="provenance").body
    second = handler.get(id="two", view="provenance").body
    assert head_one in first and "dirty='no'" in first, first
    assert head_two in second and "dirty='yes'" in second, second
    assert f"git {head_one[:8]} clean (observed)" in handler.get(id="one").body
    assert f"git {head_two[:8]} DIRTY (observed)" in handler.get(id="two").body
    assert "branch='detached'" in second and "files=2" in second
    assert "indexed bytes are not attested as HEAD" in second
    assert provenance.corpus_fingerprint(
        handler.cache.get(one)
    ) != provenance.corpus_fingerprint(handler.cache.get(two))
    # Global filters also make dirty status explicitly unknown, even when
    # no attribute selects them in this fixture's tracked Python files.
    config.write_text('[filter "ambient"]\n\tclean = cat\n', encoding="utf-8")
    inherited = handler.get(id="one", view="provenance").body
    assert head_one in inherited and "dirty='unknown'" in inherited, inherited
    assert "executable filters" in inherited
    assert f"git {head_one[:8]} dirty=UNKNOWN" in handler.get(id="one").body


def test_git_unavailable_timeout_and_no_per_hit_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source(tmp_path, "def first(): pass\ndef second(): pass\n")
    for error in (FileNotFoundError(), subprocess.TimeoutExpired("git", 2)):

        def fail(*args, failure=error, **kwargs):
            raise failure

        monkeypatch.setattr(provenance.subprocess, "run", fail)
        handler = _handler(tmp_path)
        assert "git UNAVAILABLE" in handler.search(q="function").body
        body = handler.get(id="r", view="provenance").body
        assert "head='unknown'" in body and "unavailable/partial" in body
    monkeypatch.undo()
    calls = []

    def observe(root: Path) -> provenance.GitFacts:
        calls.append(root)
        return provenance.GitFacts(state="fixture")

    monkeypatch.setattr(provenance, "_observe_git", observe)
    body = _handler(tmp_path).search(q="m", page_size=100).body
    assert "m.py/first" in body and "m.py/second" in body
    assert calls == [tmp_path]


def test_partial_walk_retains_explicitly_unverified_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _source(tmp_path)
    cache = RepoCache()
    first = cache.get(tmp_path)

    def partial(root: Path):
        yield path
        raise PermissionError("fixture")

    monkeypatch.setattr(cache_mod, "_walk_python_files", partial)
    handler = PythonHandler(hub=Hub(), roots={"r": tmp_path}, cache=cache)
    assert "PARTIAL WALK" in handler.get(id="r").body
    body = handler.get(id="r", view="provenance").body
    assert "partial/unstable" in body
    assert "retained entries unverified" in body
    assert cache.get(tmp_path).file("m.py") is first.file("m.py")


def test_failed_reparse_evicts_old_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _source(tmp_path)
    cache = RepoCache()
    cache.get(tmp_path)
    path.write_text("def changed_name(): pass\n", encoding="utf-8")

    def denied(*args, **kwargs):
        raise PermissionError("fixture")

    monkeypatch.setattr(cache_mod, "index_module", denied)
    idx = cache.get(tmp_path)
    assert idx.file("m.py") is None
    assert idx.observation is not None
    assert "PermissionError; omitted" in idx.observation.issues[0]


def test_root_disappearing_during_walk_drops_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _source(root)
    cache = RepoCache()
    cache.get(root)

    def vanished(root: Path):
        (root / "m.py").unlink()
        root.rmdir()
        yield from ()

    monkeypatch.setattr(cache_mod, "_walk_python_files", vanished)
    with pytest.raises(NotADirectoryError, match="disappeared"):
        cache.get(root)
    assert root not in cache.known_roots()


def test_aliases_share_one_git_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source(tmp_path)
    calls: list[Path] = []

    def observe(root: Path) -> provenance.GitFacts:
        calls.append(root)
        return provenance.GitFacts(state="fixture")

    monkeypatch.setattr(provenance, "_observe_git", observe)
    handler = PythonHandler(hub=Hub(), roots={"one": tmp_path, "two": tmp_path})
    assert "checkout: two@" in handler.search(q="hello").body
    assert calls == [tmp_path]


def test_git_partial_observation_scoped_budget_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source(tmp_path)
    monkeypatch.setenv("GIT_DIR", "/unrelated")
    calls = []

    def git(args, **kwargs):
        calls.append(args)
        assert 0 < kwargs["timeout"] <= 2
        assert "GIT_DIR" not in kwargs["env"]
        assert kwargs["env"]["GIT_OPTIONAL_LOCKS"] == "0"
        if "--show-toplevel" in args:
            return subprocess.CompletedProcess(args, 0, str(tmp_path), "")
        if "config" in args:
            return subprocess.CompletedProcess(args, 1, "", "")
        return subprocess.CompletedProcess(args, 128, "", "fixture")

    monkeypatch.setattr(provenance.subprocess, "run", git)
    handler = _handler(tmp_path)
    assert "head-unknown dirty=UNKNOWN PARTIAL" in handler.search(q="hello").body
    calls.clear()
    body = handler.get(id="r", view="provenance").body
    assert "partial observation" in body and "head='unknown'" in body
    assert len(calls) == 5
    assert calls[-1][-2:] == ["--", "."]


def test_git_time_budget_exhaustion_stays_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    times = iter((0.0, 3.0))
    monkeypatch.setattr(provenance.time, "monotonic", lambda: next(times))
    body = provenance._observe_git(tmp_path).detail()
    assert "TimeoutExpired" in body and "head='unknown'" in body


def test_index_without_observation_is_unknown_and_collectors_are_call_local(
    tmp_path: Path,
) -> None:
    path = _source(tmp_path)
    idx = RepoIndex.build(tmp_path, [index_module(path, qualname="m")])
    # Outside a read context, collectors have no side effects.
    provenance.note_index("r", idx)
    provenance.note_file(idx, idx.modules["m"])
    provenance.note_external(path, b"", "fixture")
    assert provenance.indexed_file("r", "m.py") is None

    class Standalone:
        roots = {"r": tmp_path}

        @provenance.with_provenance
        def get(self, **kwargs):
            from precis.response import Response

            provenance.note_index("r", idx)
            return Response(body="fixture", cost="preserved", transient=True)

    response = Standalone().get(id="r")
    assert "freshness UNKNOWN" in response.body
    assert response.cost == "preserved" and response.transient


def test_runtrace_provenance_does_not_attest_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.handlers import _python_runtrace as runtrace

    root = tmp_path / "root"
    other = tmp_path / "other"
    root.mkdir()
    other.mkdir()
    _source(root)
    _source(other)
    monkeypatch.setenv("PRECIS_PYTHON_ALLOW_EXEC", "1")
    result = runtrace.TraceResult(
        ok=True, events=(), truncated=False, exit_code=0, elapsed_s=0.0
    )
    monkeypatch.setattr(runtrace, "run_trace", lambda **kwargs: result)
    body = (
        _handler(root, other=other)
        .get(id="r", view="runtrace", entry="m:hello", cross_repo=True)
        .body
    )
    assert "checkout: other@" in body
    assert "does not attest executed bytes" in body


def test_navigation_never_executes_git_filters_or_monitors(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("Git not installed")
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.name", "Fixture")
    _git(tmp_path, "config", "user.email", "fixture@example.invalid")
    _source(tmp_path)
    _git(tmp_path, "add", "m.py")
    _git(tmp_path, "commit", "-m", "fixture")
    sentinel = tmp_path / "must-not-execute"
    _git(tmp_path, "config", "core.fsmonitor", f"touch '{sentinel}'")
    _git(tmp_path, "config", "filter.fixture.clean", f"touch '{sentinel}'")
    _git(tmp_path, "config", "filter.fixture.process", f"touch '{sentinel}'")
    (tmp_path / ".gitattributes").write_text("*.py filter=fixture\n", encoding="utf-8")
    _source(tmp_path, "def changed(): return 2\n")
    handler = _handler(tmp_path)
    body = handler.get(id="r", view="provenance").body
    assert "dirty='unknown'" in body and "executable filters" in body
    assert "dirty=UNKNOWN" in handler.get(id="r").body
    assert not sentinel.exists()


def test_large_source_budget_refusal_offers_targeted_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis._result_budget import fit_result_body

    _source(tmp_path, "value = 1\n" * 2000)
    monkeypatch.setenv("PRECIS_MAX_BODY_BYTES", "4096")
    body = _handler(tmp_path).get(id="r/m.py", view="source").body
    fitted = fit_result_body(
        body,
        verb="get",
        kind="python",
        context_limited=False,
        targeted_hint='get {"path": "python/get", "id": "r/m.py::changed"}',
        read="single",
    )
    assert 'get {"path": "python/get", "id": "r/m.py::changed"}' in fitted
    assert "… truncated: showing" in fitted
    assert "Python content:" in body


def test_aliases_of_mutable_root_keep_independent_file_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _source(tmp_path)
    old_digest = hashlib.sha256(path.read_bytes()).hexdigest()
    handler = PythonHandler(hub=Hub(), roots={"one": tmp_path, "two": tmp_path})
    get = handler.cache.get
    calls = 0

    def change_between_aliases(root: Path) -> RepoIndex:
        nonlocal calls
        idx = get(root)
        calls += 1
        if calls == 1:
            path.write_text("def changed_name(): return 2\n", encoding="utf-8")
        return idx

    monkeypatch.setattr(handler.cache, "get", change_between_aliases)
    body = handler.search(q="m", page_size=100).body
    new_digest = hashlib.sha256(path.read_bytes()).hexdigest()
    one_block = body.split("checkout: one@", 1)[1].split("checkout: two@", 1)[0]
    two_block = body.split("checkout: two@", 1)[1].split("Python content:", 1)[0]
    assert old_digest[:8] in one_block and new_digest[:8] not in one_block
    assert new_digest[:8] in two_block and old_digest[:8] not in two_block
    assert "one/m.py/hello" in body and "two/m.py/changed_name" in body


# ── dependency-pin comparison (gr569538) ────────────────────────────────


def _pinned_root(root: Path, package: str = "fixturepkg") -> None:
    """A git checkout providing ``package``: one module + a pyproject."""
    _git(root, "init")
    _git(root, "config", "user.name", "Fixture")
    _git(root, "config", "user.email", "fixture@example.invalid")
    _source(root)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{package}"\nversion = "0.0.1"\n', encoding="utf-8"
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "fixture")


def _pin_file(tmp_path: Path, body: str) -> Path:
    pin_dir = tmp_path / "pinning-project"
    pin_dir.mkdir(exist_ok=True)
    pyproject = pin_dir / "pyproject.toml"
    pyproject.write_text(body, encoding="utf-8")
    return pyproject


@pytest.fixture
def _isolate_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = tmp_path / "isolated.gitconfig"
    config.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "0")
    if shutil.which("git") is None:
        pytest.skip("Git not installed")


def test_pin_mismatch_loud_on_summary_and_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_git: None
) -> None:
    """gr569538: a mounted checkout at a stale rev must not read as the
    pinned engine — the provenance line names the mismatch."""
    root = tmp_path / "root"
    root.mkdir()
    _pinned_root(root)
    head = _git(root, "rev-parse", "HEAD")
    pinned = "0" * 40
    pin = _pin_file(
        tmp_path,
        '[tool.uv.sources]\nfixturepkg = { git = "https://example.invalid/r", '
        f'rev = "{pinned}" }}\n',
    )
    monkeypatch.setenv(provenance.PIN_PYPROJECT_ENV, str(pin))
    handler = _handler(root)
    line = next(ln for ln in handler.get(id="r").body.splitlines() if "checkout:" in ln)
    assert "PIN MISMATCH fixturepkg" in line
    assert head[:8] in line
    detail = handler.get(id="r", view="provenance").body
    assert "verdict=MISMATCH" in detail
    assert "index does not reflect the pinned engine" in detail
    assert head in detail and pinned[:12] in detail


@pytest.mark.parametrize("pinlen", [40, 12])
def test_pin_match_silent_in_summary_named_in_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_git: None, pinlen: int
) -> None:
    """A matching rev pin (full or short sha) stays off the one-line
    summary; the drill-down records that the check ran and matched."""
    root = tmp_path / "root"
    root.mkdir()
    _pinned_root(root)
    head = _git(root, "rev-parse", "HEAD")
    pin = _pin_file(
        tmp_path,
        '[tool.uv.sources]\nfixturepkg = { git = "https://example.invalid/r", '
        f'rev = "{head[:pinlen]}" }}\n',
    )
    monkeypatch.setenv(provenance.PIN_PYPROJECT_ENV, str(pin))
    handler = _handler(root)
    assert "PIN" not in handler.get(id="r").body
    detail = handler.get(id="r", view="provenance").body
    assert "verdict=match" in detail
    assert f"pinned rev '{head[:pinlen]}'" in detail


def test_pin_tag_resolves_in_local_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_git: None
) -> None:
    """A tag pin resolves through the checkout's own refs: HEAD at the
    tag matches, a moved HEAD mismatches, an unknown tag is UNVERIFIED."""
    root = tmp_path / "root"
    root.mkdir()
    _pinned_root(root)
    _git(root, "tag", "-a", "-m", "v1", "v1.0.0")
    pin = _pin_file(
        tmp_path,
        '[tool.uv.sources]\nfixturepkg = { git = "https://example.invalid/r", '
        'tag = "v1.0.0" }\n',
    )
    monkeypatch.setenv(provenance.PIN_PYPROJECT_ENV, str(pin))
    handler = _handler(root)
    assert "verdict=match" in handler.get(id="r", view="provenance").body
    _source(root, "def hello(): return 2\n")
    _git(root, "commit", "-am", "move")
    assert "PIN MISMATCH fixturepkg" in handler.get(id="r").body
    _git(root, "tag", "-d", "v1.0.0")
    assert "pin fixturepkg UNVERIFIED" in handler.get(id="r").body


def test_pin_branch_verifies_commit_identity_not_branch_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_git: None
) -> None:
    """A branch pin names remote lineage: sitting on the named branch is
    not verification (a stale commit on that branch must not read as
    match). Commit identity comes from the clone's remote-tracking refs;
    without one the verdict is UNVERIFIED, and a HEAD off the recorded
    remote head is MISMATCH."""
    root = tmp_path / "root"
    root.mkdir()
    _pinned_root(root)
    head = _git(root, "rev-parse", "HEAD")
    pin = _pin_file(
        tmp_path,
        '[tool.uv.sources]\nfixturepkg = { git = "https://example.invalid/r", '
        'branch = "release" }\n',
    )
    monkeypatch.setenv(provenance.PIN_PYPROJECT_ENV, str(pin))
    handler = _handler(root)
    _git(root, "checkout", "-b", "release")
    assert "pin fixturepkg UNVERIFIED" in handler.get(id="r").body
    detail = handler.get(id="r", view="provenance").body
    assert "verdict=UNVERIFIED" in detail and "remote head" in detail
    # A fetched remote head for the pinned branch establishes identity.
    _git(root, "update-ref", "refs/remotes/origin/release", head)
    detail = handler.get(id="r", view="provenance").body
    assert "verdict=match" in detail
    assert "refs/remotes/origin/release" in detail
    # HEAD moved past the recorded remote head: mismatch, on-branch or not.
    _source(root, "def hello(): return 2\n")
    _git(root, "commit", "-am", "move")
    assert "PIN MISMATCH fixturepkg" in handler.get(id="r").body
    moved = _git(root, "rev-parse", "HEAD")
    _git(root, "checkout", "--detach", "HEAD")
    assert "PIN MISMATCH fixturepkg" in handler.get(id="r").body
    # Two remote-tracking refs in agreement still verify; in conflict
    # the verdict falls back to UNVERIFIED rather than picking one.
    _git(root, "update-ref", "refs/remotes/origin/release", moved)
    _git(root, "update-ref", "refs/remotes/upstream/release", moved)
    assert "verdict=match" in handler.get(id="r", view="provenance").body
    _git(root, "update-ref", "refs/remotes/upstream/release", head)
    assert "pin fixturepkg UNVERIFIED" in handler.get(id="r").body


def test_pin_branch_matches_complete_branch_path_after_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_git: None
) -> None:
    """Review td663785: the pin must equal the whole branch path after
    the remote component. ``refs/remotes/origin/feature/release`` is
    ``origin``'s ``feature/release`` head — suffix matching let a
    ``release`` pin borrow it and report a false match; a slashed pin
    still resolves by its complete path."""
    root = tmp_path / "root"
    root.mkdir()
    _pinned_root(root)
    head = _git(root, "rev-parse", "HEAD")
    pin = _pin_file(
        tmp_path,
        '[tool.uv.sources]\nfixturepkg = { git = "https://example.invalid/r", '
        'branch = "release" }\n',
    )
    monkeypatch.setenv(provenance.PIN_PYPROJECT_ENV, str(pin))
    handler = _handler(root)
    _git(root, "update-ref", "refs/remotes/origin/feature/release", head)
    # The only remote-tracking ref names a different branch.
    assert "pin fixturepkg UNVERIFIED" in handler.get(id="r").body
    detail = handler.get(id="r", view="provenance").body
    assert "no remote-tracking ref for branch 'release'" in detail
    # A slashed pin still verifies against its complete path.
    pin.write_text(
        '[tool.uv.sources]\nfixturepkg = { git = "https://example.invalid/r", '
        'branch = "feature/release" }\n',
        encoding="utf-8",
    )
    detail = handler.get(id="r", view="provenance").body
    assert "verdict=match" in detail
    assert "refs/remotes/origin/feature/release" in detail


def test_pinning_pyproject_finds_project_above_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wheel install lives at ``<proj>/.venv/lib/pythonX/site-packages/
    precis`` — deeper than the generic walk reaches from the package dir.
    Discovery locates the venv root by ``pyvenv.cfg`` and continues the
    pyproject search above it."""
    import precis

    project = tmp_path / "proj"
    venv = project / ".venv"
    pkg = venv / "lib" / "python3.12" / "site-packages" / "precis"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (venv / "pyvenv.cfg").write_text("home = /somewhere\n", encoding="utf-8")
    pyproject = project / "pyproject.toml"
    pyproject.write_text('[project]\nname = "precis"\n', encoding="utf-8")
    monkeypatch.setattr(precis, "__file__", str(pkg / "__init__.py"))
    assert provenance._pinning_pyproject() == pyproject
    pyproject.unlink()
    assert provenance._pinning_pyproject() is None


def test_pin_unpinned_unchecked_and_missing_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_git: None
) -> None:
    """No git pin for the package, no package name at the root, and no
    pinning pyproject at all each get an honest — and quiet — verdict."""
    root = tmp_path / "root"
    root.mkdir()
    _pinned_root(root)
    pin = _pin_file(tmp_path, "[tool.uv.sources]\nother = { git = 'x' }\n")
    monkeypatch.setenv(provenance.PIN_PYPROJECT_ENV, str(pin))
    handler = _handler(root)
    detail = handler.get(id="r", view="provenance").body
    assert "no git pin" in detail and "PIN MISMATCH" not in detail
    (root / "pyproject.toml").unlink()
    assert "Pin: unchecked" in handler.get(id="r", view="provenance").body
    (root / "pyproject.toml").write_text(
        '[project]\nname = "fixturepkg"\nversion = "0.0.1"\n', encoding="utf-8"
    )
    monkeypatch.setenv(provenance.PIN_PYPROJECT_ENV, str(tmp_path / "nonexistent.toml"))
    assert "no pinning pyproject" in handler.get(id="r", view="provenance").body
    assert "PIN" not in handler.get(id="r").body


def test_pin_direct_git_requirement_and_head_unobserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolate_git: None
) -> None:
    """A ``pkg @ git+url@ref`` requirement pins like ``rev``; an
    unobserved HEAD reports UNVERIFIED rather than guessing."""
    root = tmp_path / "root"
    root.mkdir()
    _pinned_root(root)
    head = _git(root, "rev-parse", "HEAD")
    pin = _pin_file(
        tmp_path,
        "[project]\ndependencies = [\n"
        f'    "fixturepkg @ git+https://example.invalid/r@{head}",\n'
        "]\n",
    )
    monkeypatch.setenv(provenance.PIN_PYPROJECT_ENV, str(pin))
    handler = _handler(root)
    assert "verdict=match" in handler.get(id="r", view="provenance").body
    monkeypatch.setattr(
        provenance, "_observe_git", lambda *a, **k: provenance.GitFacts()
    )
    assert "pin fixturepkg UNVERIFIED (indexed HEAD unobserved)" in (
        handler.get(id="r").body
    )
