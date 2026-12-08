"""Tests for `precis.handlers.python.PythonHandler`.

DB-free — the python kind is in-memory by design. Each test stands up
a tiny repo in `tmp_path`, constructs the handler, and exercises the
read paths and search.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput, NotFound, Unsupported
from precis.handlers.python import (
    PythonHandler,
    _identifier_terms,
    _is_test_path,
    _parse_id,
)
from tests.hintcheck import assert_hints_round_trip

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _write(repo: Path, rel: str, content: str) -> Path:
    file = repo / rel
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")
    return file


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A small but realistic Python repo: package + module + class."""
    _write(tmp_path, "pkg/__init__.py", '"""pkg root."""\n')
    _write(
        tmp_path,
        "pkg/m.py",
        '''
        """Module-level docstring."""

        from os.path import join


        def helper(x: int) -> int:
            """A helper."""
            return x + 1


        class Greeter:
            """Says hi."""

            def greet(self, name: str) -> str:
                """Greet a name."""
                return helper(len(name))

            def shout(self, name: str) -> str:
                return self.greet(name).upper()
        ''',
    )
    return tmp_path


@pytest.fixture
def handler(repo: Path) -> PythonHandler:
    return PythonHandler(hub=Hub(), roots={"r": repo})


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


def test_construct_rejects_missing_root(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not a directory"):
        PythonHandler(hub=Hub(), roots={"r": tmp_path / "no-such-dir"})


def test_construct_rejects_invalid_alias(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="invalid python repo alias"):
        PythonHandler(hub=Hub(), roots={"bad/alias": tmp_path})


def test_construct_resolves_paths(tmp_path: Path) -> None:
    """Roots get path-resolved at construction so later equality checks work."""
    handler = PythonHandler(hub=Hub(), roots={"r": tmp_path})
    assert handler.roots["r"] == tmp_path.resolve()


def test_default_snapshot_dir_env(tmp_path: Path, monkeypatch) -> None:
    """``PRECIS_PYTHON_INDEX_CACHE``: unset → the shared cache root, a
    path → that path, ``off``/empty → snapshots disabled (gr525769)."""
    from precis.handlers.python import _default_snapshot_dir

    monkeypatch.delenv("PRECIS_PYTHON_INDEX_CACHE", raising=False)
    assert _default_snapshot_dir() is not None
    monkeypatch.setenv("PRECIS_PYTHON_INDEX_CACHE", str(tmp_path / "snap"))
    assert _default_snapshot_dir() == tmp_path / "snap"
    monkeypatch.setenv("PRECIS_PYTHON_INDEX_CACHE", "off")
    assert _default_snapshot_dir() is None
    monkeypatch.setenv("PRECIS_PYTHON_INDEX_CACHE", "")
    assert _default_snapshot_dir() is None


# ---------------------------------------------------------------------------
# Address parser
# ---------------------------------------------------------------------------


def test_parse_id_alias_only() -> None:
    p = _parse_id("repo")
    assert p.alias == "repo"
    assert p.file is None
    assert p.qualname is None


def test_parse_id_alias_slash_file() -> None:
    p = _parse_id("repo/pkg/m.py")
    assert p.alias == "repo"
    assert p.file == "pkg/m.py"
    assert p.qualname is None


def test_parse_id_qualname() -> None:
    p = _parse_id("repo::pkg.m.Class.method")
    assert p.alias == "repo"
    assert p.qualname == "pkg.m.Class.method"
    assert p.file is None


def test_parse_id_line_range() -> None:
    p = _parse_id("repo/m.py~L10-L20")
    assert p.start_line == 10
    assert p.end_line == 20


def test_parse_id_line_range_unprefixed_end() -> None:
    """Trailing form `~L10-20` (no second `L`) also parses."""
    p = _parse_id("repo/m.py~L10-20")
    assert p.start_line == 10
    assert p.end_line == 20


def test_parse_id_single_line() -> None:
    p = _parse_id("repo/m.py~L42")
    assert p.start_line == 42
    assert p.end_line == 42


def test_parse_id_block_selector() -> None:
    """Non-line-range selectors are stored as block_selector verbatim."""
    p = _parse_id("repo/m.py~Greeter.greet")
    assert p.block_selector == "Greeter.greet"
    assert p.start_line is None


def test_parse_id_param_selector_on_qualname() -> None:
    """`~<name>` on a `::` id is the params drill-down (gr520905)."""
    p = _parse_id("repo::pkg.Class.method~arg")
    assert p.qualname == "pkg.Class.method"
    assert p.block_selector == "arg"


def test_parse_id_rejects_inverted_range() -> None:
    with pytest.raises(BadInput, match="end < start"):
        _parse_id("repo/m.py~L20-L10")


def test_parse_id_rejects_empty() -> None:
    with pytest.raises(BadInput, match="empty id"):
        _parse_id("")


# ---------------------------------------------------------------------------
# get — index / overview
# ---------------------------------------------------------------------------


def test_get_no_id_lists_repos(handler: PythonHandler) -> None:
    out = handler.get()
    assert "1 repo" in out.body
    assert "r " in out.body or "r\t" in out.body or "r " in out.body


def test_get_slash_lists_repos(handler: PythonHandler) -> None:
    """The `/` sentinel is also accepted."""
    out = handler.get(id="/")
    assert "1 repo" in out.body


def test_get_with_no_roots_configured(tmp_path: Path) -> None:
    handler = PythonHandler(hub=Hub(), roots={})
    out = handler.get()
    assert "no repos configured" in out.body


def test_get_alias_renders_overview(handler: PythonHandler) -> None:
    out = handler.get(id="r")
    assert "Python repo overview" in out.body
    assert "Modules:" in out.body
    assert "Symbols:" in out.body


def test_get_unknown_alias_raises(handler: PythonHandler) -> None:
    with pytest.raises(NotFound, match="unknown python repo"):
        handler.get(id="nonexistent")


# ---------------------------------------------------------------------------
# get — toc view
# ---------------------------------------------------------------------------


def test_get_toc_view_lists_modules(handler: PythonHandler) -> None:
    out = handler.get(id="r", view="toc")
    assert "TOC" in out.body
    assert "__init__.py" in out.body
    assert "m.py" in out.body


def test_get_toc_on_file_rejected(handler: PythonHandler) -> None:
    with pytest.raises(BadInput, match="applies to a repo"):
        handler.get(id="r/pkg/m.py", view="toc")


# ---------------------------------------------------------------------------
# get — file outline
# ---------------------------------------------------------------------------


def test_get_file_outline_default(handler: PythonHandler) -> None:
    out = handler.get(id="r/pkg/m.py")
    assert "outline" in out.body
    assert "IMPORTS" in out.body
    assert "FUNCTIONS" in out.body
    assert "CLASSES" in out.body
    assert "Greeter" in out.body
    assert "def helper" in out.body


def test_get_file_outline_explicit_view(handler: PythonHandler) -> None:
    out = handler.get(id="r/pkg/m.py", view="outline")
    assert "outline" in out.body


@pytest.mark.parametrize(
    "address", ["r/scripts/round~cmd_supersede", "r::round.cmd_supersede"]
)
def test_get_extensionless_python_script_symbol(tmp_path: Path, address: str) -> None:
    _write(
        tmp_path,
        "scripts/round",
        """
        #!/usr/bin/env python3
        def cmd_supersede():
            return 'superseded'

        def unrelated():
            return 'unrelated'
        """,
    )
    handler = PythonHandler(hub=Hub(), roots={"r": tmp_path})

    out = handler.get(id=address, view="source")

    assert "return 'superseded'" in out.body
    assert "def unrelated" not in out.body


def test_get_unknown_file_raises(handler: PythonHandler) -> None:
    with pytest.raises(NotFound, match="not found in repo"):
        handler.get(id="r/no/such/file.py")


def test_imports_render_skips_future_and_redundant_aliases(
    handler: PythonHandler,
) -> None:
    """`from __future__ import annotations` shouldn't appear; bare `from
    os.path import join` should appear without `as join`."""
    out = handler.get(id="r/pkg/m.py")
    assert "__future__" not in out.body
    assert "os.path.join" in out.body
    assert "as join" not in out.body


def test_outline_elides_giant_top_level_function_signature(tmp_path: Path) -> None:
    """A `put`-shaped 70-param function shouldn't dominate the outline's
    token cost — module FUNCTIONS section elides it, class METHODS
    section elides it too."""
    params = ", ".join(f"p{i}: int" for i in range(1, 71))  # 70 params
    _write(tmp_path, "pkg/__init__.py", "")
    _write(
        tmp_path,
        "pkg/big.py",
        f"""
        def put({params}) -> None:
            pass


        class C:
            def m(self, {params}) -> None:
                pass
        """,
    )
    handler = PythonHandler(hub=Hub(), roots={"r": tmp_path})
    out = handler.get(id="r/pkg/big.py")
    assert "… +64 more" in out.body
    assert "p70" not in out.body
    assert "-> None" in out.body


def test_outline_short_signature_unchanged(handler: PythonHandler) -> None:
    """A signature under the param/length budget renders verbatim."""
    out = handler.get(id="r/pkg/m.py")
    assert "def helper(x: int) -> int" in out.body


# ---------------------------------------------------------------------------
# get — file source
# ---------------------------------------------------------------------------


def test_get_file_source_full(handler: PythonHandler) -> None:
    out = handler.get(id="r/pkg/m.py", view="source")
    # The 'def helper' line is in there, with the full source.
    assert "def helper" in out.body
    # Header has file:line range.
    assert "r/pkg/m.py:1-" in out.body


def test_get_file_source_line_range(handler: PythonHandler) -> None:
    """Track A line range returns just those lines."""
    out = handler.get(id="r/pkg/m.py~L1-L3")
    assert "r/pkg/m.py:1-3" in out.body
    # Only the first 3 lines of the file should be in there.
    content = out.body.split("\n\nPython content:\n", 1)[-1]
    source_body = out.body.splitlines()[0] + "\n" + content
    body_after_header = source_body.split("\n", 3)[-1].split("\nrange:", 1)[0]
    assert body_after_header.count("\n") <= 4  # header + 3 lines + trailing nl


def test_get_file_source_clamps_oversize_range(handler: PythonHandler) -> None:
    """A range past EOF clamps to the actual line count rather than crashing."""
    out = handler.get(id="r/pkg/m.py~L1-L9999")
    assert "r/pkg/m.py:1-" in out.body
    # End line in the header is finite, much less than 9999.
    header = out.body.splitlines()[0]
    end = int(header.rsplit("-", 1)[1])
    assert end < 1000


def test_get_file_source_wholly_out_of_range_raises_bad_input(
    handler: PythonHandler,
) -> None:
    """gr311337: a range entirely past EOF must raise BadInput, not
    silently clamp to an empty body. `pkg/m.py` has well under 100
    lines, so L99999-100010 doesn't touch the file at all."""
    with pytest.raises(BadInput, match="outside file"):
        handler.get(id="r/pkg/m.py~L99999-100010")


def test_get_file_source_wholly_out_of_range_single_line(
    handler: PythonHandler,
) -> None:
    """Same check for a single-line selector (no ``-end``) past EOF."""
    with pytest.raises(BadInput, match="outside file"):
        handler.get(id="r/pkg/m.py~L99999")


# ---------------------------------------------------------------------------
# get — symbol drill-down
# ---------------------------------------------------------------------------


def test_get_symbol_default_outline(handler: PythonHandler) -> None:
    out = handler.get(id="r::pkg.m.Greeter")
    assert "pkg/m.py/Greeter" in out.body
    assert "(class," in out.body
    assert "Methods:" in out.body
    assert "greet" in out.body
    assert "shout" in out.body


def test_get_symbol_shows_calls_from(handler: PythonHandler) -> None:
    """The class drill-down aggregates calls from each of its methods."""
    out = handler.get(id="r::pkg.m.Greeter")
    # `greet` calls `helper` (an in-module function).
    assert "pkg/m.py/helper" in out.body
    # `shout` calls `self.greet` (resolves to pkg.m.Greeter.greet).
    assert "pkg/m.py/Greeter/greet" in out.body


def test_get_symbol_source(handler: PythonHandler) -> None:
    out = handler.get(id="r::pkg.m.helper", view="source")
    assert "def helper" in out.body
    # Header carries the symbol's actual line range (start 6 in the dedented
    # fixture: docstring + blank + import + blank + def helper).
    assert "pkg/m.py:" in out.body


def test_get_symbol_keeps_full_giant_signature(tmp_path: Path) -> None:
    """Symbol drill-down is the "show me everything" view — unlike the
    outline, the header signature is never elided."""
    params = ", ".join(f"p{i}: int" for i in range(1, 71))  # 70 params
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/big.py", f"def put({params}) -> None:\n    pass\n")
    handler = PythonHandler(hub=Hub(), roots={"r": tmp_path})
    out = handler.get(id="r::pkg.big.put")
    assert "p70: int" in out.body
    assert "… +" not in out.body


def test_get_symbol_dunder_init_resolves_to_package(
    handler: PythonHandler,
) -> None:
    """gr635831: `r::pkg.__init__` names the package's `__init__.py`,
    which indexes under the bare `pkg` qualname."""
    out = handler.get(id="r::pkg.__init__", view="source")
    assert "pkg root." in out.body


def test_get_unknown_symbol_raises(handler: PythonHandler) -> None:
    with pytest.raises(NotFound, match="symbol .* not found"):
        handler.get(id="r::pkg.m.NoSuchSymbol")


def test_get_unknown_symbol_suggests_close_match(handler: PythonHandler) -> None:
    """gr563571: a wrong module path used to dead-end on a bare search
    hint — the NotFound names the corrected qualname in id form."""
    with pytest.raises(NotFound) as exc:
        handler.get(id="r::pkg.WRONG.Greeter.greet")
    text = str(exc.value)
    assert "did you mean" in text
    assert 'get {"path": "python/get", "id": "r/pkg/m.py/Greeter/greet"}' in text
    assert 'search {"t": "python"' in text


def test_get_unknown_symbol_fuzzy_leaf_match(handler: PythonHandler) -> None:
    """A misspelt leaf still surfaces the same-leaf-adjacent candidate."""
    with pytest.raises(NotFound) as exc:
        handler.get(id="r::pkg.m.Greeter.greett")
    assert '"id": "r/pkg/m.py/Greeter/greet"' in str(exc.value)


def test_get_unknown_symbol_no_match_keeps_search_fallback(
    handler: PythonHandler,
) -> None:
    """A qualname with no near neighbour still gets the search next."""
    with pytest.raises(NotFound) as exc:
        handler.get(id="r::pkg.m.ZZZZQQQ")
    text = str(exc.value)
    assert "did you mean" not in text
    assert 'search {"t": "python"' in text


def test_get_unknown_symbol_module_constant_points_at_lines(
    tmp_path: Path,
) -> None:
    """gr573036: a module-level constant is a real name but not an
    indexable symbol — the miss names the file/lines read that shows it."""
    _write(tmp_path, "pkg/__init__.py", "")
    _write(
        tmp_path,
        "pkg/m.py",
        """
        LIMIT: frozenset[int] = frozenset(
            {1, 2, 3}
        )


        def f() -> None:
            pass
        """,
    )
    handler = PythonHandler(hub=Hub(), roots={"r": tmp_path})
    with pytest.raises(NotFound) as exc:
        handler.get(id="r::pkg.m.LIMIT")
    text = str(exc.value)
    assert "module-level name" in text
    assert '"id": "r/pkg/m.py~L1-L3"' in text
    assert '"view": "source"' in text
    assert 'search {"t": "python"' in text


def test_get_unknown_symbol_import_reexport_names_real_qualname(
    tmp_path: Path,
) -> None:
    """gr573036: `mod::name` on an in-repo re-export names the qualname
    the symbol actually lives under."""
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/m.py", "def helper() -> None:\n    pass\n")
    _write(tmp_path, "pkg/m2.py", "from .m import helper\n")
    handler = PythonHandler(hub=Hub(), roots={"r": tmp_path})
    with pytest.raises(NotFound) as exc:
        handler.get(id="r::pkg.m2.helper")
    text = str(exc.value)
    assert "'helper' is imported into pkg.m2" in text
    assert 'get {"path": "python/get", "id": "r/pkg/m.py/helper"}' in text


def test_get_unknown_symbol_external_import_names_it(handler: PythonHandler) -> None:
    """A `mod::name` miss on an out-of-repo import says it is external."""
    with pytest.raises(NotFound) as exc:
        handler.get(id="r::pkg.m.join")
    text = str(exc.value)
    assert "'join' is imported into pkg.m (os.path.join)" in text
    assert '"id": "r/pkg/m.py"' in text


def test_get_unknown_symbol_member_miss_offers_module_outline(
    handler: PythonHandler,
) -> None:
    """A real module with no such member offers its outline as the
    honest answer to "what is in it" (gr573036)."""
    with pytest.raises(NotFound) as exc:
        handler.get(id="r::pkg.m.NoSuchSymbol")
    text = str(exc.value)
    assert "pkg.m has no 'NoSuchSymbol' member" in text
    assert 'get {"path": "python/get", "id": "r/pkg/m.py"}' in text


def test_get_block_selector_resolves_local_symbol(handler: PythonHandler) -> None:
    """`~Greeter.greet` on a file resolves to the symbol's drill-down view."""
    out = handler.get(id="r/pkg/m.py~Greeter.greet")
    assert "pkg/m.py/Greeter/greet" in out.body
    assert "method" in out.body


def test_get_block_selector_unknown_raises(handler: PythonHandler) -> None:
    with pytest.raises(NotFound, match="no symbol"):
        handler.get(id="r/pkg/m.py~Nonexistent")


# ---------------------------------------------------------------------------
# get — view validation
# ---------------------------------------------------------------------------


def test_unknown_view_raises_with_options(handler: PythonHandler) -> None:
    with pytest.raises(Unsupported) as ei:
        handler.get(id="r/pkg/m.py", view="bogus")
    assert ei.value.options is not None
    assert "outline" in ei.value.options


def test_view_source_on_alias_alone_rejected(handler: PythonHandler) -> None:
    with pytest.raises(BadInput, match="requires a file or symbol"):
        handler.get(id="r", view="source")


# ---------------------------------------------------------------------------
# search
# ---------------------------------------------------------------------------


def test_search_finds_symbol_by_name(handler: PythonHandler) -> None:
    out = handler.search(q="greet")
    assert "greet" in out.body.lower()
    assert "r/pkg/m.py/Greeter" in out.body or "r/pkg/m.py/Greeter/greet" in out.body


def test_search_no_match(handler: PythonHandler) -> None:
    out = handler.search(q="zzzfrobnicate-nothing")
    assert "no python symbols match" in out.body


def test_search_view_refuses_with_get_directions(handler: PythonHandler) -> None:
    """gr567275: ``view=`` reached search from callers who wanted the
    repo/symbol views — the refusal names ``mode=`` here and the
    ``get(kind='python', …, view=…)`` calls that own views."""
    with pytest.raises(BadInput) as exc:
        handler.search(q="greet", scope="r", view="index")
    text = str(exc.value)
    assert "takes no view='index'" in text
    assert "view= is a get argument" in text
    nxt = str(exc.value.next)
    assert '"view": "toc"' in nxt and '"view": "outline"' in nxt


def test_search_no_match_includes_recovery_next_section(
    handler: PythonHandler,
) -> None:
    """Regression for MCP critic round 2: the empty-search response
    used to be a bare 'no matches' line. It now carries a ``Next:``
    section pointing at ``view='entries'`` (for browsing main
    functions) and the repo listing view.
    """
    out = handler.search(q="zzzfrobnicate-nothing")
    # Headline first.
    assert "no python symbols match" in out.body
    # Structured recovery trailer must be present.
    assert "Next:" in out.body
    assert '"view": "entries"' in out.body
    # Without a scope= the "widen to all repos" hint must NOT show —
    # we're already searching all repos.
    assert "widen to all repos" not in out.body


def test_search_no_match_with_scope_suggests_widening(
    handler: PythonHandler,
) -> None:
    """When ``scope=`` narrowed the search, the first recovery hint
    must be 'widen to all repos' — the most common cause of a
    scoped-search miss is a typo in the scope itself."""
    # Scope to a file that doesn't contain the query.
    out = handler.search(q="zzznothing", scope="r/pkg/m.py")
    assert "no python symbols match" in out.body
    assert "Next:" in out.body
    assert "widen to all repos" in out.body
    # The widened-call itself must drop the ``scope=`` argument.
    # The *description* mentions ``drop scope=`` in prose, so we
    # isolate just the call column. After D2 (TOON-ified Next:
    # blocks), the row is ``<description>\t<call>`` so the call is
    # the right side of the tab split.
    widen_line = next(ln for ln in out.body.splitlines() if "widen to all repos" in ln)
    _, _, call_part = widen_line.partition("\t")
    assert "scope=" not in call_part


def test_search_no_match_qualified_symbol_roots_note_is_prose(
    handler: PythonHandler,
) -> None:
    """hint-audit item 4: the PRECIS_PYTHON_ROOTS advice used to be a
    fake call-column entry (``# check PRECIS_PYTHON_ROOTS`` — a shell
    comment, not a verb call). It's now a prose line outside the
    Next: table, and every real hint in the table still round-trips."""
    out = handler.search(q="some.dotted.path.nothing")
    assert "no python symbols match" in out.body
    assert "PRECIS_PYTHON_ROOTS" in out.body
    assert "# check PRECIS_PYTHON_ROOTS" not in out.body

    def dispatch(verb: str, kwargs: dict) -> object:
        kwargs.pop("kind", None)
        return getattr(handler, verb)(**kwargs)

    hints = assert_hints_round_trip(out.body, dispatch)
    assert all("PRECIS_PYTHON_ROOTS" not in h for h in hints)


def test_search_requires_q(handler: PythonHandler) -> None:
    with pytest.raises(BadInput, match="search requires"):
        handler.search()


def test_search_pattern_prose_query_narrows_to_identifier(
    handler: PythonHandler,
) -> None:
    """gr525768: a natural-language query in pattern mode AND-ed every
    token to zero hits and left the caller no recovery. The handler
    now retries the identifier-like tokens server-side, longest
    first, and the response names the term it narrowed to."""
    out = handler.search(q="Greeter class that says hello", mode="pattern")
    assert "no python symbols match" not in out.body
    assert "query narrowed to 'Greeter'" in out.body
    assert "r/pkg/m.py/Greeter" in out.body


def test_search_pattern_retry_skips_nonmatching_longest(
    handler: PythonHandler,
) -> None:
    """The retries walk tokens longest-first and take the first that
    hits — here 'zzzlongtoken' misses and 'greet' wins."""
    out = handler.search(q="zzzlongtoken greet", mode="pattern")
    assert "query narrowed to 'greet'" in out.body
    assert "r/pkg/m.py/Greeter/greet" in out.body


def test_search_pattern_still_empty_suggests_bare_hybrid_retry(
    handler: PythonHandler,
) -> None:
    """When even the narrowed retries miss, the empty response names
    the bare-symbol retry under the meaning-aware mode."""
    out = handler.search(q="zork midas frobnicate dingle", mode="pattern")
    assert "no python symbols match" in out.body
    retry_line = next(ln for ln in out.body.splitlines() if '"mode": "hybrid"' in ln)
    assert '"q": "frobnicate"' in retry_line  # longest token

    def dispatch(verb: str, kwargs: dict) -> object:
        kwargs.pop("kind", None)
        return getattr(handler, verb)(**kwargs)

    assert_hints_round_trip(out.body, dispatch)


def test_identifier_terms_equal_length_order_is_deterministic() -> None:
    """Equal-length identifier tokens sort by name, not hash-seeded
    set order — the token the narrowing retry picks can't depend on
    PYTHONHASHSEED."""
    assert _identifier_terms("zz aaa bbb") == ["aaa", "bbb", "zz"]
    # Input order doesn't matter: same tokens, same output.
    assert _identifier_terms("bbb zz aaa") == ["aaa", "bbb", "zz"]
    assert _identifier_terms("aaa aaa") == ["aaa"]  # deduped


def test_search_pattern_single_token_miss_unchanged(
    handler: PythonHandler,
) -> None:
    """Single-token pattern queries get the pre-existing recovery
    trailer only — no bare-symbol retry (it would just echo q)."""
    out = handler.search(q="zzzsingle", mode="pattern")
    assert "no python symbols match" in out.body
    assert '"mode": "hybrid"' not in out.body
    assert "Next:" in out.body


def test_search_scope_to_repo(handler: PythonHandler) -> None:
    """Scope=alias still searches the whole repo (only one alias here)."""
    out = handler.search(q="helper", scope="r")
    assert "pkg/m.py/helper" in out.body


def test_search_scope_to_file(handler: PythonHandler) -> None:
    """Scope='alias/path' restricts to a single file."""
    out = handler.search(q="helper", scope="r/pkg/m.py")
    assert "pkg/m.py/helper" in out.body


def test_search_scope_unknown_alias_raises(handler: PythonHandler) -> None:
    with pytest.raises(NotFound, match="no python repo matches scope"):
        handler.search(q="x", scope="missing-alias")


# ---------------------------------------------------------------------------
# Empty root (gr520147)
# ---------------------------------------------------------------------------
# A host dir bind-mounted into a container VM that does not share it comes
# up EMPTY inside — the alias then served a bare 0-file corpus and plain
# not-founds. Every surface now says the root is empty, and why.


@pytest.fixture
def empty_handler(tmp_path: Path) -> PythonHandler:
    (tmp_path / "cli").mkdir()
    return PythonHandler(hub=Hub(), roots={"cli": tmp_path / "cli"})


def test_get_symbol_on_empty_root_says_why(empty_handler: PythonHandler) -> None:
    with pytest.raises(NotFound, match="root 'cli' is empty"):
        empty_handler.get(id="cli::precis.cli.convert_draft_lists")


def test_get_file_on_empty_root_says_why(empty_handler: PythonHandler) -> None:
    with pytest.raises(NotFound, match="root 'cli' is empty"):
        empty_handler.get(id="cli/precis/mcp.py")


def test_eye_on_empty_root_says_why(empty_handler: PythonHandler) -> None:
    with pytest.raises(NotFound, match="root 'cli' is empty"):
        empty_handler.eye(id="cli::precis.cli.anything")


def test_search_scoped_to_empty_root_reports_it(
    empty_handler: PythonHandler,
) -> None:
    out = empty_handler.search(q="anything", scope="cli")
    assert "root 'cli' is empty" in out.body
    # The per-root provenance summary line stops reading as a healthy
    # 0-file corpus too.
    assert "corpus EMPTY" in out.body


def test_empty_root_overview_names_the_empty_corpus(
    empty_handler: PythonHandler,
) -> None:
    out = empty_handler.get(id="cli")
    assert "corpus EMPTY" in out.body


def test_empty_root_reason_no_py_files(tmp_path: Path) -> None:
    """A root holding files but no .py gets the other reason."""
    (tmp_path / "cli").mkdir()
    (tmp_path / "cli" / "README.txt").write_text("x\n", encoding="utf-8")
    handler = PythonHandler(hub=Hub(), roots={"cli": tmp_path / "cli"})
    out = handler.search(q="anything", scope="cli")
    assert "no .py files" in out.body


def test_search_page_size_limits_results(repo: Path) -> None:
    """page_size caps the result count even when many symbols match."""
    # Add a noisy file so we have plenty of matches for 'def'.
    _write(
        repo,
        "pkg/many.py",
        "def a(): pass\ndef b(): pass\ndef c(): pass\ndef d(): pass\n",
    )
    handler = PythonHandler(hub=Hub(), roots={"r": repo})
    out = handler.search(q="pkg", page_size=2)
    # Header reports the actual hit count (≤ 2).
    header = out.body.splitlines()[0]
    assert header.startswith("# ")
    n = int(header.split()[1])
    assert n <= 2


# ---------------------------------------------------------------------------
# Multi-repo
# ---------------------------------------------------------------------------


def test_two_roots_independent(tmp_path: Path) -> None:
    """Two aliases see only their own files."""
    r1 = tmp_path / "r1"
    r2 = tmp_path / "r2"
    _write(r1, "pkg/__init__.py", "")
    _write(r1, "pkg/a.py", "def in_r1(): pass\n")
    _write(r2, "pkg/__init__.py", "")
    _write(r2, "pkg/b.py", "def in_r2(): pass\n")

    handler = PythonHandler(hub=Hub(), roots={"r1": r1, "r2": r2})
    out1 = handler.get(id="r1", view="toc")
    out2 = handler.get(id="r2", view="toc")
    assert "a.py" in out1.body and "b.py" not in out1.body
    assert "b.py" in out2.body and "a.py" not in out2.body


def test_search_across_repos(tmp_path: Path) -> None:
    """No scope → search every configured repo."""
    r1 = tmp_path / "r1"
    r2 = tmp_path / "r2"
    _write(r1, "pkg/__init__.py", "")
    _write(r1, "pkg/a.py", "def special_thing_one(): pass\n")
    _write(r2, "pkg/__init__.py", "")
    _write(r2, "pkg/b.py", "def special_thing_two(): pass\n")

    handler = PythonHandler(hub=Hub(), roots={"r1": r1, "r2": r2})
    out = handler.search(q="special_thing")
    assert "r1/pkg/a.py/special_thing_one" in out.body
    assert "r2/pkg/b.py/special_thing_two" in out.body


# ---------------------------------------------------------------------------
# search — test-symbol down-weighting
# ---------------------------------------------------------------------------


def test_search_ranks_implementation_above_test_symbol(tmp_path: Path) -> None:
    """An implementation symbol outranks a test symbol with the same
    substring match, but the test symbol is still returned."""
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/core.py", "def command(): pass\n")
    _write(tmp_path, "tests/test_core.py", "def test_command(): pass\n")

    handler = PythonHandler(hub=Hub(), roots={"r": tmp_path})
    out = handler.search(q="command")
    lines = out.body.splitlines()
    impl_line = next(i for i, ln in enumerate(lines) if "r/pkg/core.py/command" in ln)
    # `tests/` has no `__init__.py`, so it's a package boundary itself —
    # the qualname drops the `tests.` prefix (see `_qualname_for_file`).
    test_line = next(
        i for i, ln in enumerate(lines) if "r/tests/test_core.py/test_command" in ln
    )
    # Results are ranked best-first, so the implementation hit must
    # appear before the test hit — not filtered out, just down-weighted.
    assert impl_line < test_line


def test_is_test_path_tests_dir() -> None:
    assert _is_test_path("tests/test_x.py") is True


def test_is_test_path_implementation_file() -> None:
    assert _is_test_path("src/precis/handlers/python.py") is False


def test_is_test_path_basename_rule_without_tests_dir() -> None:
    """A `test_*.py` basename counts even without a `tests/` root dir."""
    assert _is_test_path("src/foo/test_helper.py") is True


# ---------------------------------------------------------------------------
# search — mode='literal' (gr520148)
# ---------------------------------------------------------------------------


@pytest.fixture
def lit_repo(tmp_path: Path) -> Path:
    """String constants at module, class, function and nested-def scope."""
    _write(tmp_path, "pkg/__init__.py", '"""pkg root."""\n')
    _write(
        tmp_path,
        "pkg/consts.py",
        '''
        """Constants module."""

        FEATURE_TYPES = {"keepout": "a routing block", "route": "a trace"}


        class Reader:
            FTYPE = "keepout"

            def read(self, row: dict) -> str:
                if row.get("ftype") == "keepout":
                    return "blocked"
                return "other"
        ''',
    )
    _write(
        tmp_path,
        "pkg/other.py",
        '''
        """Other."""

        def describe() -> str:
            return "keepout zone"
        ''',
    )
    return tmp_path


@pytest.fixture
def lit_handler(lit_repo: Path) -> PythonHandler:
    return PythonHandler(hub=Hub(), roots={"r": lit_repo})


def test_literal_finds_every_use_of_a_value(lit_handler: PythonHandler) -> None:
    """'keepout' sits in a module-scope dict, a class attribute and a
    function body — all three, with file:line and enclosing qualname,
    and NOT the different value 'keepout zone'."""
    out = lit_handler.search(q="keepout", mode="literal")
    assert "r/pkg/consts.py" in out.body
    assert "r/pkg/consts.py/Reader" in out.body
    assert "r/pkg/consts.py/Reader/read" in out.body
    assert "pkg/consts.py:" in out.body
    assert "pkg/other.py" not in out.body


def test_literal_accepts_a_quoted_query(lit_handler: PythonHandler) -> None:
    """Grep habit passes the quotes along — they strip to the value."""
    out = lit_handler.search(q='"keepout"', mode="literal")
    assert "r/pkg/consts.py/Reader/read" in out.body


def test_literal_verbatim_alias(lit_handler: PythonHandler) -> None:
    out = lit_handler.search(q="keepout", mode="verbatim")
    assert "r/pkg/consts.py/Reader/read" in out.body


def test_literal_matches_the_whole_value_not_a_fragment(
    lit_handler: PythonHandler,
) -> None:
    """'keepout zone' is its own constant — a search for 'keepout' must
    not return it, and vice versa."""
    out = lit_handler.search(q="keepout zone", mode="literal")
    assert "r/pkg/other.py/describe" in out.body
    assert "pkg/consts.py" not in out.body


def test_literal_scope_to_qualname(lit_handler: PythonHandler) -> None:
    out = lit_handler.search(
        q="keepout", mode="literal", scope="r::pkg.consts.Reader.read"
    )
    assert "r/pkg/consts.py/Reader/read" in out.body
    assert "r/pkg/consts.py/Reader\n" not in out.body
    assert "FEATURE_TYPES" not in out.body


def test_literal_scope_to_file(lit_handler: PythonHandler) -> None:
    out = lit_handler.search(q="keepout zone", mode="literal", scope="r/pkg/other.py")
    assert "r/pkg/other.py/describe" in out.body


def test_literal_no_match_names_whole_value_semantics(
    lit_handler: PythonHandler,
) -> None:
    out = lit_handler.search(q="no-such-value", mode="literal")
    assert "no python string literal equals" in out.body
    assert "whole value" in out.body


def test_literal_empty_needle_raises(lit_handler: PythonHandler) -> None:
    with pytest.raises(BadInput, match="non-empty"):
        lit_handler.search(q='""', mode="literal")


def test_search_no_match_bare_token_suggests_literal_mode(
    handler: PythonHandler,
) -> None:
    """gr520146: a token that missed as a symbol may be a string VALUE —
    the recovery trailer names mode='literal'."""
    out = handler.search(q="zzzfrobnicate")
    assert '"mode": "literal"' in out.body


def test_search_no_match_phrase_skips_literal_hint(handler: PythonHandler) -> None:
    out = handler.search(q="some concept phrase zzznothing")
    assert '"mode": "literal"' not in out.body


# ---------------------------------------------------------------------------
# get — view='params' and the ~<param> selector (gr520905)
# ---------------------------------------------------------------------------


@pytest.fixture
def params_repo(tmp_path: Path) -> Path:
    """A method with docs, an undocumented arg, and a stale doc entry."""
    _write(tmp_path, "pkg/__init__.py", "")
    _write(
        tmp_path,
        "pkg/board.py",
        '''
        class Board:
            """A board."""

            def net(self, current: float = 1.5, name: str = "x", speed: int = 0) -> str:
                """Route a net.

                Args:
                    current (float): Max current in amps. Sustained, not peak.
                    name (str): Net label.
                    legacy (int): Removed parameter.
                """
                return name
        ''',
    )
    return tmp_path


@pytest.fixture
def params_handler(params_repo: Path) -> PythonHandler:
    return PythonHandler(hub=Hub(), roots={"r": params_repo})


def test_params_view_renders_toon_header(params_handler: PythonHandler) -> None:
    out = params_handler.get(id="r::pkg.board.Board.net", view="params")
    assert "params[4]{name\thint\tdefault\tdoc\tline}" in out.body
    # Signature fields merge in; `self` is not a param.
    assert "current\tfloat\t1.5\tMax current in amps." in out.body
    assert not any(line.startswith("self\t") for line in out.body.splitlines())
    # The doc cell carries the first sentence only.
    assert "Sustained, not peak" not in out.body


def test_params_view_notes_drift_both_ways(params_handler: PythonHandler) -> None:
    out = params_handler.get(id="r::pkg.board.Board.net", view="params")
    assert "drift: no doc entry: speed" in out.body
    assert "drift: documented, not in signature: legacy" in out.body


def test_params_short_qualname_resolves(params_handler: PythonHandler) -> None:
    out = params_handler.get(id="r::Board.net", view="params")
    assert "params[4]" in out.body
    assert "r/pkg/board.py/Board/net" in out.body


def test_params_ambiguous_short_qualname_lists_candidates(tmp_path: Path) -> None:
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/a.py", "class Board:\n    def net(self, x):\n        pass\n")
    _write(tmp_path, "pkg/b.py", "class Board:\n    def net(self, y):\n        pass\n")
    h = PythonHandler(hub=Hub(), roots={"r": tmp_path})
    with pytest.raises(BadInput) as ei:
        h.get(id="r::Board.net", view="params")
    assert ei.value.options is not None
    assert "r/pkg/a.py/Board/net" in ei.value.options
    assert "r/pkg/b.py/Board/net" in ei.value.options


def test_params_param_selector_returns_full_doc(params_handler: PythonHandler) -> None:
    out = params_handler.get(id="r::pkg.board.Board.net~current")
    assert "pkg/board.py/Board/net~current" in out.body
    assert "Max current in amps." in out.body
    # The full doc — not just the first-sentence cell.
    assert "Sustained, not peak." in out.body


def test_params_param_selector_doc_only_param(params_handler: PythonHandler) -> None:
    """A documented-but-absent name still answers with its doc."""
    out = params_handler.get(id="r::pkg.board.Board.net~legacy")
    assert "Removed parameter." in out.body
    assert "drift: doc-only" in out.body


def test_params_param_selector_unknown_param(params_handler: PythonHandler) -> None:
    with pytest.raises(NotFound, match="no param 'bogus'"):
        params_handler.get(id="r::pkg.board.Board.net~bogus")


def test_params_view_on_class_rejected(params_handler: PythonHandler) -> None:
    with pytest.raises(BadInput, match="function or method"):
        params_handler.get(id="r::pkg.board.Board", view="params")


def test_params_view_on_file_id_rejected(params_handler: PythonHandler) -> None:
    with pytest.raises(BadInput, match="takes a symbol id"):
        params_handler.get(id="r/pkg/board.py", view="params")


def test_params_no_docstring_renders_signature_rows(tmp_path: Path) -> None:
    """No docstring: the table still lists signature args, docs empty."""
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/bare.py", "def f(x: int, y=2):\n    return x\n")
    h = PythonHandler(hub=Hub(), roots={"r": tmp_path})
    out = h.get(id="r::pkg.bare.f", view="params")
    assert "params[2]{name\thint\tdefault\tdoc\tline}" in out.body
    assert "x\tint" in out.body
    assert "no docstring" in out.body


def test_params_selector_refused_on_other_views(
    params_handler: PythonHandler,
) -> None:
    """`~<param>` on a non-params view refuses instead of being dropped."""
    for view in ("callgraph", "tests", "impact", "outline", "source", "toc"):
        with pytest.raises(BadInput) as ei:
            params_handler.get(id="r::pkg.board.Board.net~current", view=view)
        assert ei.value.next == "~param only applies to view='params' or a bare get"


def test_params_selector_still_works_on_params_view(
    params_handler: PythonHandler,
) -> None:
    """`view='params'` + `~<param>` is the same drill-down as a bare get."""
    out = params_handler.get(id="r::pkg.board.Board.net~current", view="params")
    assert "Max current in amps." in out.body


def test_params_selector_on_file_id_unaffected(params_handler: PythonHandler) -> None:
    """A `~<name>` selector on a file id is Track B, not a param — no refusal."""
    out = params_handler.get(id="r/pkg/board.py~Board.net", view="source")
    assert "def net" in out.body
