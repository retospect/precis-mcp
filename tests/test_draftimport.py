"""Pure (no-DB) tests for the LaTeX→draft importer.

Covers the structural walker, the container-list model, inline de-macro
(cites/glossary/values), and the deferred cross-reference round-trip
(forward refs included). The DB writer (`run_import`) is exercised by the
integration gate.
"""

from __future__ import annotations

from precis.draftimport.demacro import (
    demacro,
    harvest_macros,
    harvest_param_macros,
    labels_in,
    resolve_deferred,
    strip_annotations,
)
from precis.draftimport.tex import Chunk, plan_blocks, walk_document


def _kinds(node: Chunk) -> list[str]:
    out = []
    for c in node.children:
        out.append(c.kind)
        out.extend(_kinds(c))
    return out


def test_walk_nests_headings_and_lists() -> None:
    body = r"""
\section{Intro}
First para.

\subsection{Detail}
\begin{itemize}
\item one
\item two
\end{itemize}
"""
    tree = walk_document(body)
    # Intro(heading) > [para, Detail(heading) > [ulist > item,item]]
    intro = tree.children[0]
    assert intro.kind == "heading" and intro.text == "Intro"
    detail = intro.children[-1]
    assert detail.kind == "heading" and detail.text == "Detail"
    ulist = detail.children[0]
    assert ulist.kind == "ulist"
    assert [c.kind for c in ulist.children] == ["item", "item"]


def test_heading_label_glued_captured_in_meta() -> None:
    """``\\label{...}`` immediately after a heading command — no blank
    line, still on the same "line" of content — is that heading's own
    label, not whatever chunk the remaining body happens to emit first
    (gripe 271293)."""
    body = r"""
\section{Foo}\label{sec:foo}
Some prose right after, no blank line before it.
"""
    tree = walk_document(body)
    heading = tree.children[0]
    assert heading.kind == "heading" and heading.text == "Foo"
    assert heading.meta.get("label") == "sec:foo"
    # and the label doesn't leak into the following paragraph's text
    para = heading.children[0]
    assert "label" not in (para.text or "")


def test_heading_label_standalone_paragraph_variant_captured_in_meta() -> None:
    """The same anchor, but as its own paragraph (blank line on both
    sides) before any other section content — also the heading's own
    label (gripe 271293)."""
    body = r"""
\section{Foo}

\label{sec:foo}

Some prose describing the section.
"""
    tree = walk_document(body)
    heading = tree.children[0]
    assert heading.kind == "heading" and heading.text == "Foo"
    assert heading.meta.get("label") == "sec:foo"


def test_heading_label_embedded_in_title_captured_in_meta() -> None:
    """``\\label{...}`` embedded directly inside the heading command's own
    argument (``\\section{Foo\\label{sec:foo}}``) is also captured, and
    stripped out of the rendered title text (gripe 271293)."""
    body = r"\section{Foo\label{sec:foo}}" + "\nSome prose.\n"
    tree = walk_document(body)
    heading = tree.children[0]
    assert heading.text == "Foo"
    assert heading.meta.get("label") == "sec:foo"


def test_bare_tabular_becomes_table_not_paragraph() -> None:
    body = r"\section{S}\begin{tabular}{ll}a & b\\\end{tabular}"
    kinds = _kinds(walk_document(body))
    assert "table" in kinds
    assert "tabular" not in " ".join(kinds)


def test_ragged_gfm_table_body_degrades_to_raw_flagged_not_raises() -> None:
    """A `tabular` body that happens to be GFM-shaped but ragged (a row
    narrower than the header) used to crash `normalize_table` (BadInput)
    and abort the whole `.tex` import; it must instead degrade — per
    chunk, never propagating — to the same raw-body + needs-table-review
    chunk a genuinely unparsable table gets (pre-ship review regression)."""
    ragged_gfm = "| A | B | C |\n| --- | --- | --- |\n| x | y |"
    body = "\\begin{tabular}{lll}\n" + ragged_gfm + "\n\\end{tabular}"

    chunks = plan_blocks(body)  # must not raise

    assert [c.kind for c in chunks] == ["table"]
    tbl = chunks[0]
    assert tbl.meta.get("flag") == "needs-table-review"
    assert "table" not in tbl.meta
    assert "caption" not in tbl.meta
    assert ragged_gfm in tbl.text


def test_bib_paths_in_reads_declared_bibs(tmp_path) -> None:
    """The bibliography is resolved from the document's own
    \\bibliography{}/\\addbibresource{} command (master-relative), not a
    directory glob — so a sibling references/ folder is found and a shared
    stray .bib isn't mis-grabbed."""
    from precis.draftimport.tex import bib_paths_in

    (tmp_path / "references").mkdir()
    real = tmp_path / "references" / "references.bib"
    real.write_text("@article{k, title={T}}", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    # \bibliography path is relative to the master dir (here tmp_path)
    body = r"text \cite{k}. \bibliography{references/references}"
    assert bib_paths_in(body, tmp_path) == [real.resolve()]
    # bare name + comma list + addbibresource all resolve; missing ones drop
    (tmp_path / "extra.bib").write_text("@book{b,}", encoding="utf-8")
    body2 = r"\addbibresource{extra.bib}\bibliography{references/references,missing}"
    assert bib_paths_in(body2, tmp_path) == [
        (tmp_path / "extra.bib").resolve(),
        real.resolve(),
    ]


def test_resolve_key_matches_cite_key_alias(monkeypatch) -> None:
    """A plain bib key (no DOI/arXiv shape) resolves by matching a paper's
    ``cite_key`` alias directly — not only via the .bib's DOI."""
    import types

    from precis.draftimport.resolve import resolve_key

    calls: dict[str, list] = {"ident": [], "cite_key": []}

    def find_paper_ref_by_identifier(value):
        calls["ident"].append(value)
        return None  # plain key detects as no scheme

    def find_ref_by_identifier(scheme, value, *, kind=None):
        calls["cite_key"].append((scheme, value, kind))
        return (
            5155
            if (scheme == "cite_key" and value == "zhao2024PdInCo" and kind == "paper")
            else None
        )

    def _ident_for_cite_key(ref_id, *a, **k):
        return [("cite_key", "zhao2024pdinco")]

    store = types.SimpleNamespace(
        find_paper_ref_by_identifier=find_paper_ref_by_identifier,
        find_ref_by_identifier=find_ref_by_identifier,
        ref_identifiers_for=_ident_for_cite_key,
        insert_ref_identifiers=lambda *a, **k: None,
        pool=types.SimpleNamespace(),
    )
    # _ref_cite_key reads the slug via the pool; stub it on the namespace path
    import precis.draftimport.resolve as R

    monkeypatch.setattr(R, "_ref_cite_key", lambda s, rid: "zhao2024pdinco")
    slug, via, ref_id, quarantine = resolve_key(store, "zhao2024PdInCo", None)
    assert ref_id == 5155 and via == "cite_key"
    assert quarantine is None
    assert ("cite_key", "zhao2024PdInCo", "paper") in calls["cite_key"]


def _resolve_store(**over):
    """A SimpleNamespace store landing ref 5155 via DOI for resolve_key
    tests — ``_ref_cite_key``/``_ref_author_year`` are monkeypatched by
    each test (same pattern as the cite_key-alias test above)."""
    import types

    base = {
        "find_paper_ref_by_identifier": lambda value: (
            5155 if value == "10.9/wrong" else None
        ),
        "find_ref_by_identifier": lambda *a, **k: None,
        "insert_ref_identifiers": lambda *a, **k: None,
        "upsert_stub_paper": lambda **k: (5155, "stub-slug"),
        "pool": types.SimpleNamespace(),
    }
    base.update(over)
    return types.SimpleNamespace(**base)


def _entry(**kw):
    from precis.draftimport.tex import BibEntry

    fields = {
        "key": "kochetov17",
        "doi": "10.9/wrong",
        "author": "Kochetov, B. A. and Someone, E.",
        "year": "2017",
    }
    fields.update(kw)
    return BibEntry(**fields)


def test_resolve_key_quarantines_author_mismatch(monkeypatch) -> None:
    """gr517275: the entry's DOI lands ref 5155, but its first author
    disagrees — the bib key must NOT be written as a cite_key alias."""
    import precis.draftimport.resolve as R

    written: list = []
    store = _resolve_store(
        insert_ref_identifiers=lambda *a, **k: written.append((a, k))
    )
    monkeypatch.setattr(R, "_ref_cite_key", lambda s, rid: "wood2017isambard")
    monkeypatch.setattr(
        R, "_ref_author_year", lambda s, rid: ([{"family": "Wood"}], 2017)
    )
    slug, via, ref_id, quarantine = R.resolve_key(store, "kochetov17", _entry())
    assert (slug, via, ref_id) == ("wood2017isambard", "doi", 5155)
    assert quarantine is not None and "kochetov" in quarantine
    assert written == []


def test_resolve_key_quarantines_year_mismatch(monkeypatch) -> None:
    """``eddaoudi10`` vs a 2001 paper — 2-digit years compare mod 100."""
    import precis.draftimport.resolve as R

    written: list = []
    store = _resolve_store(
        insert_ref_identifiers=lambda *a, **k: written.append((a, k))
    )
    monkeypatch.setattr(R, "_ref_cite_key", lambda s, rid: "eddaoudi2001")
    monkeypatch.setattr(
        R, "_ref_author_year", lambda s, rid: ([{"family": "Eddaoudi"}], 2001)
    )
    slug, via, ref_id, quarantine = R.resolve_key(
        store, "eddaoudi10", _entry(author="Eddaoudi, M.", year="2010")
    )
    assert quarantine is not None and "year" in quarantine
    assert written == []


def test_resolve_key_writes_alias_on_agreement(monkeypatch) -> None:
    import precis.draftimport.resolve as R

    written: list = []
    store = _resolve_store(
        insert_ref_identifiers=lambda *a, **k: written.append((a, k))
    )
    monkeypatch.setattr(R, "_ref_cite_key", lambda s, rid: "kochetov2017")
    monkeypatch.setattr(
        R,
        "_ref_author_year",
        lambda s, rid: ([{"family": "Kochetov"}], 2017),
    )
    slug, via, ref_id, quarantine = R.resolve_key(store, "kochetov17", _entry())
    assert quarantine is None
    assert written == [((5155, [("cite_key", "kochetov17", "tex-import")]), {})]


def test_resolve_key_writes_alias_when_side_missing(monkeypatch) -> None:
    """Missing author or year on either side is no evidence of mismatch —
    the alias write proceeds as today."""
    import precis.draftimport.resolve as R

    for authors, year, entry_kw in (
        (None, 2017, {}),
        ([{"family": "Kochetov"}], None, {}),
        ([{"family": "Kochetov"}], 2017, {"author": None}),
        ([{"family": "Kochetov"}], 2017, {"year": None}),
    ):
        written: list = []
        store = _resolve_store(
            insert_ref_identifiers=lambda *a, _w=written, **k: _w.append((a, k))
        )
        monkeypatch.setattr(R, "_ref_cite_key", lambda s, rid: "kochetov2017")
        monkeypatch.setattr(
            R, "_ref_author_year", lambda s, rid, a=authors, y=year: (a, y)
        )
        slug, via, ref_id, quarantine = R.resolve_key(
            store, "kochetov17", _entry(**entry_kw)
        )
        assert quarantine is None and written, (authors, year, entry_kw)


def test_resolve_key_year_off_by_one_accepted(monkeypatch) -> None:
    """Ruling: |bib_year - ref_year| <= 1 agrees — the .bib's online-first
    year and the ref's issue year legitimately differ by one."""
    import precis.draftimport.resolve as R

    for bib_year, ref_year in (("2016", 2017), ("2018", 2017), ("2000", 1999)):
        written: list = []
        store = _resolve_store(
            insert_ref_identifiers=lambda *a, _w=written, **k: _w.append((a, k))
        )
        monkeypatch.setattr(R, "_ref_cite_key", lambda s, rid: "kochetov2017")
        monkeypatch.setattr(
            R,
            "_ref_author_year",
            lambda s, rid, y=ref_year: ([{"family": "Kochetov"}], y),
        )
        slug, via, ref_id, quarantine = R.resolve_key(
            store, "kochetov17", _entry(year=bib_year)
        )
        assert quarantine is None and written, (bib_year, ref_year)


def test_resolve_key_year_off_by_two_quarantined(monkeypatch) -> None:
    """Two years apart is real disagreement, not an epub/issue drift."""
    import precis.draftimport.resolve as R

    written: list = []
    store = _resolve_store(
        insert_ref_identifiers=lambda *a, **k: written.append((a, k))
    )
    monkeypatch.setattr(R, "_ref_cite_key", lambda s, rid: "kochetov2017")
    monkeypatch.setattr(
        R, "_ref_author_year", lambda s, rid: ([{"family": "Kochetov"}], 2017)
    )
    slug, via, ref_id, quarantine = R.resolve_key(
        store, "kochetov17", _entry(year="2015")
    )
    assert quarantine is not None and "year" in quarantine
    assert written == []


def test_resolve_key_full_year_century_off_quarantined(monkeypatch) -> None:
    """r2 S1: mod-100 compares a 2-digit bib year only — a full bib year
    a century off the ref must quarantine (1920 vs 2020 read as d=0
    under the old rule)."""
    import precis.draftimport.resolve as R

    for bib_year in ("1920", "1919"):
        written: list = []
        store = _resolve_store(
            insert_ref_identifiers=lambda *a, _w=written, **k: _w.append((a, k))
        )
        monkeypatch.setattr(R, "_ref_cite_key", lambda s, rid: "kochetov2020")
        monkeypatch.setattr(
            R, "_ref_author_year", lambda s, rid: ([{"family": "Kochetov"}], 2020)
        )
        slug, via, ref_id, quarantine = R.resolve_key(
            store, "kochetov17", _entry(year=bib_year)
        )
        assert quarantine is not None and "year" in quarantine, bib_year
        assert written == []


def test_resolve_key_latex_accented_surname_matches(monkeypatch) -> None:
    """Ruling: LaTeX accent commands in the bib author field decode to
    the letter before comparing — ``Ko{\\v{c}}i`` equals ``Kočí``/``Koci``."""
    import precis.draftimport.resolve as R

    for ref_family, bib_author in (
        ("Kočí", "Ko{\\v{c}}i, J."),
        ("Koci", "Ko{\\v{c}}i, J."),
        ("Müller", 'M{\\"u}ller, A.'),
        ("Muller", 'M{\\"u}ller, A.'),
        ("Martinez", "Mart{\\'i}nez, B."),
    ):
        written: list = []
        store = _resolve_store(
            insert_ref_identifiers=lambda *a, _w=written, **k: _w.append((a, k))
        )
        monkeypatch.setattr(R, "_ref_cite_key", lambda s, rid: "k2017")
        monkeypatch.setattr(
            R,
            "_ref_author_year",
            lambda s, rid, f=ref_family: ([{"family": f}], 2017),
        )
        slug, via, ref_id, quarantine = R.resolve_key(
            store, "k2017x", _entry(author=bib_author)
        )
        assert quarantine is None and written, (ref_family, bib_author, quarantine)


def test_demacro_cite_uses_keymap() -> None:
    out = demacro(r"see \cite{miller2012}.", keymap={"miller2012": "miller12"})
    assert "[§miller12]" in out
    assert "miller2012" not in out


def test_custom_cite_macro_keys_are_collected() -> None:
    """A custom macro that expands to a cite (methane's
    \\deepcite{key}{page}{quote}) must surface its key through the
    cite_resolver — that's how run_import builds the keymap, so a key missed
    here leaks as a dangling [§key]."""
    pmac = harvest_param_macros(
        r"\newcommand{\deepcite}[3]{``#3'' --- \cite{#1}, p.~#2}"
    )
    seen: list[str] = []

    def collect(c):  # mirrors run_import's key collector
        seen.extend(c.keys)
        return ""

    demacro(
        r"\deepcite{he2023methanotrophica}{1}{A quote.}",
        param_macros=pmac,
        cite_resolver=collect,
    )
    assert seen == ["he2023methanotrophica"]


def test_demacro_param_macro_from_definition() -> None:
    macros = harvest_macros("")
    pmac = harvest_param_macros(r"\newcommand{\POR}[1]{\textbf{Plan of Record:} #1}")
    out = demacro(r"\POR{ship it}", macros=macros, param_macros=pmac)
    assert out == "Plan of Record: ship it"


def test_forward_ref_round_trip() -> None:
    # \ref points *forward* to a label created later; resolve after the fact.
    raw = r"See Section~\ref{sec:later}. \label{sec:here}"
    assert labels_in(raw) == ["sec:here"]
    cleaned = demacro(raw)
    assert "[dc@sec:later]" in cleaned
    # writing pass builds the full label map across all chunks (dc<id> handles),
    # then resolves to the single-bracket [[handle]] form:
    label_map = {"sec:later": "dc742", "sec:here": "dc31"}
    missing: list[str] = []
    final = resolve_deferred(cleaned, labels=label_map, unresolved=missing)
    assert "[dc742]" in final
    assert not missing


def test_unresolved_ref_degrades_and_is_flagged() -> None:
    cleaned = demacro(r"see \cref{fig:dropped}.")
    missing: list[str] = []
    final = resolve_deferred(cleaned, labels={}, unresolved=missing)
    assert "[dc@" not in final  # no dangling token
    assert missing == ["fig:dropped"]


def test_limit_sections_truncates_to_n_headings() -> None:
    from precis.draftimport.build import _limit_sections

    body = r"Front matter.\section{A}a\section{B}b\section{C}c"
    tree = _limit_sections(walk_document(body), 2)
    headings = [c.text for c in tree.children if c.kind == "heading"]
    assert headings == ["A", "B"]  # C dropped; front matter kept


def test_extract_annotations_captures_notes_as_sentinels() -> None:
    from precis.draftimport.demacro import extract_annotations

    body = (
        r"Para. \mtechq{TQ-1}{Largest cage?}"
        "\n\n"
        r"More. \mrev{RIG-1}{MAJOR}{Overlaps logic-switching.}"
    )
    out, notes = extract_annotations(body)
    assert "⟦note:0⟧" in out and "⟦note:1⟧" in out
    assert notes[0] == {"type": "techq", "code": "TQ-1", "text": "Largest cage?"}
    assert notes[1] == {
        "type": "review",
        "code": "RIG-1",
        "sev": "major",
        "text": "Overlaps logic-switching.",
    }
    # the macros themselves are gone from the prose
    assert "mtechq" not in out and "mrev" not in out


def test_strip_annotations_handles_multiparagraph_arg() -> None:
    # a \mtechq whose 2nd arg spans a blank line must be removed whole,
    # not split mid-argument by the block splitter.
    raw = "Before.\n\n\\mtechq{TQ-1}{A question.\n\nWith two paragraphs.}\n\nAfter."
    out = strip_annotations(raw)
    assert "mtechq" not in out
    assert "Before." in out and "After." in out
