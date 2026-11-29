"""Tests for marker.py post-processing: junk detection, link stripping,
and the small-block merge pass."""

from __future__ import annotations

from pathlib import Path

import pytest

from precis.ingest.marker import (
    _JUNK_HEADING_RE,
    _MD_LINK_RE,
    _MERGE_TARGET_CHARS,
    _assign_pages,
    _clean_text,
    _fitz_fallback,
    _fitz_page_texts,
    _mark_junk,
    _match_captions,
    _merge_small_blocks,
    _strip_margin_line_numbers_blocks,
    _strip_running_lines,
    extract_pdf_text,
    strip_margin_line_numbers,
)


class TestJunkHeadingRegex:
    @pytest.mark.parametrize(
        "text",
        [
            "OPEN ACCESS",
            "Open Access",
            "OPEN  ACCESS",
            "COPYRIGHT",
            "Copyright",
            "CITATION",
            "REVIEWED BY Yashwant Bisht, Uttaranchal University, India",
            "Reviewed by John Smith",
            "EDITED BY Jane Doe",
            "Edited by Someone",
            "*CORRESPONDENCE",
            "CORRESPONDENCE",
            "Correspondence",
            "RECEIVED 12 January 2025",
            "ACCEPTED 5 March 2025",
            "PUBLISHED 10 March 2025",
            "HANDLING EDITOR John",
            "ASSOCIATE EDITOR Jane",
            "TYPE Original Research",
        ],
    )
    def test_matches_junk(self, text):
        assert _JUNK_HEADING_RE.match(text), f"Expected match: {text!r}"

    @pytest.mark.parametrize(
        "text",
        [
            "Introduction",
            "1. Methods",
            "Results and Discussion",
            "Acknowledgments",
            "References",
            "Abstract",
            "Experimental Procedures",
            "2.1 Surface Characterization",
        ],
    )
    def test_does_not_match_real_headings(self, text):
        assert not _JUNK_HEADING_RE.match(text), f"Should not match: {text!r}"


class TestMarkJunk:
    def test_junk_heading_and_followers(self):
        blocks = [
            {
                "type": "section_header",
                "text": "OPEN ACCESS",
                "section_path": ["OPEN ACCESS"],
            },
            {
                "type": "text",
                "text": "Some boilerplate.",
                "section_path": ["OPEN ACCESS"],
            },
            {
                "type": "section_header",
                "text": "Introduction",
                "section_path": ["Introduction"],
            },
            {"type": "text", "text": "Real content.", "section_path": ["Introduction"]},
        ]
        result = _mark_junk(blocks)
        assert result[0]["type"] == "junk"
        assert result[1]["type"] == "junk"
        assert result[2]["type"] == "section_header"
        assert result[3]["type"] == "text"

    def test_multiple_junk_sections(self):
        blocks = [
            {
                "type": "section_header",
                "text": "OPEN ACCESS",
                "section_path": ["OPEN ACCESS"],
            },
            {"type": "text", "text": "OA text.", "section_path": ["OPEN ACCESS"]},
            {
                "type": "section_header",
                "text": "COPYRIGHT",
                "section_path": ["COPYRIGHT"],
            },
            {"type": "text", "text": "Copyright text.", "section_path": ["COPYRIGHT"]},
            {
                "type": "section_header",
                "text": "CITATION",
                "section_path": ["CITATION"],
            },
            {"type": "text", "text": "Citation text.", "section_path": ["CITATION"]},
            {
                "type": "section_header",
                "text": "Introduction",
                "section_path": ["Introduction"],
            },
            {
                "type": "text",
                "text": "Actual content.",
                "section_path": ["Introduction"],
            },
        ]
        result = _mark_junk(blocks)
        for i in range(6):
            assert result[i]["type"] == "junk", f"Block {i} should be junk"
        assert result[6]["type"] == "section_header"
        assert result[7]["type"] == "text"

    def test_no_junk_when_no_frontmatter(self):
        blocks = [
            {
                "type": "section_header",
                "text": "Introduction",
                "section_path": ["Introduction"],
            },
            {"type": "text", "text": "Content.", "section_path": ["Introduction"]},
            {"type": "section_header", "text": "Methods", "section_path": ["Methods"]},
            {"type": "text", "text": "More content.", "section_path": ["Methods"]},
        ]
        result = _mark_junk(blocks)
        assert all(b["type"] != "junk" for b in result)

    def test_junk_does_not_leak_past_real_heading(self):
        blocks = [
            {
                "type": "section_header",
                "text": "REVIEWED BY Someone",
                "section_path": ["REVIEWED BY Someone"],
            },
            {
                "type": "text",
                "text": "Reviewer info.",
                "section_path": ["REVIEWED BY Someone"],
            },
            {
                "type": "section_header",
                "text": "1. Introduction",
                "section_path": ["1. Introduction"],
            },
            {
                "type": "text",
                "text": "Real intro.",
                "section_path": ["1. Introduction"],
            },
            {
                "type": "text",
                "text": "More intro.",
                "section_path": ["1. Introduction"],
            },
        ]
        result = _mark_junk(blocks)
        assert result[0]["type"] == "junk"
        assert result[1]["type"] == "junk"
        assert result[2]["type"] == "section_header"
        assert result[3]["type"] == "text"
        assert result[4]["type"] == "text"

    def test_preserves_block_text(self):
        """Junk detection changes type but preserves text."""
        blocks = [
            {
                "type": "section_header",
                "text": "COPYRIGHT",
                "section_path": ["COPYRIGHT"],
            },
            {"type": "text", "text": "© 2025 Authors", "section_path": ["COPYRIGHT"]},
        ]
        result = _mark_junk(blocks)
        assert result[0]["text"] == "COPYRIGHT"
        assert result[1]["text"] == "© 2025 Authors"


class TestMatchCaptions:
    """gr632958: figure chunks held bare ``![](…)`` placeholders while
    their legends sat as separate paragraphs — the matcher missed the
    publisher dressings (``**Figure 1.**``, ``FIGURE 3 |``) and the
    caption-before-figure order."""

    @staticmethod
    def _figure(text=""):
        return {"type": "figure", "text": text}

    @staticmethod
    def _text(text):
        return {"type": "text", "text": text}

    def test_next_block_caption_binds(self):
        blocks = [self._figure(), self._text("Figure 1: a schematic.")]
        result = _match_captions(blocks)
        assert len(result) == 1
        assert result[0]["text"] == "Figure 1: a schematic."

    def test_bold_marker_caption_binds(self):
        """The gr632958 corpus shape: ``**Figure 1.**`` emphasis."""
        blocks = [
            self._figure('<span id="page-5-0"></span>![](_page_5_Figure_2.jpeg)'),
            self._text("**Figure 1.** (A) Schematic illustration."),
        ]
        result = _match_captions(blocks)
        assert len(result) == 1
        assert result[0]["text"].startswith("**Figure 1.** (A) Schematic")
        # The image placeholder is gone but the page anchor survives.
        assert "![" not in result[0]["text"]
        assert '<span id="page-5-0"></span>' in result[0]["text"]

    @pytest.mark.parametrize(
        "caption",
        [
            "Figure 2. XRD patterns of the samples.",
            "Fig. 16. Temperature dependence.",
            "FIGURE 3 | Atomic structure of the interface.",
            "**Figure 4** | Cyclic voltammograms.",
            "**Figure 5.** Charge-discharge profiles.",
            "Figures 6 and 7. Combined view.",
        ],
    )
    def test_caption_dressings_bind(self, caption):
        blocks = [self._figure(), self._text(caption)]
        result = _match_captions(blocks)
        assert len(result) == 1
        assert result[0]["text"] == caption

    @pytest.mark.parametrize(
        "caption",
        [
            "**FIGURE 1** (a) Schematic illustration of the cell.",
            "**FIGURE 3** The scheme illustrates the plating behaviour.",
            "**Fig. 1 a** Schematic illustration of the LFP NP.",
            "**Fig. 4 \u2009a** Comparison of the cycling performance.",
            "**FIGURE <sup>6</sup>** (a) Possible CO2 reduction paths.",
            "**Figures 6 and 7.** Combined view of the spectra.",
        ],
    )
    def test_bold_label_captions_bind(self, caption):
        """td634883: the emphasis-closed label (``**FIGURE 1** (a)…``)
        wears no separator — the bold run itself is the legend signal.
        Half the held-corpus captions take this shape; the separator
        rule alone left every one of them orphaned."""
        blocks = [self._figure(), self._text(caption)]
        result = _match_captions(blocks)
        assert len(result) == 1
        assert result[0]["text"] == caption

    @pytest.mark.parametrize(
        "prose",
        [
            "Figure 4h–j present the dQ/dV plots during cycling.",
            "Figure 5f–h present the ex situ XPS spectra.",
            "Figure [6d] shows the Nyquist plots of pristine GaAs.",
            "Figure 3a illustrates the GCD profiles of the electrode.",
            "*Figure 1* shows the XPS spectra of the samples.",
        ],
    )
    def test_prose_mentions_still_refuse(self, prose):
        """td634883: a panel range (``4h–j``) is a lettered panel span,
        not label-plus-dash — the dash after a panel letter must not
        count as the caption separator, or prose gets stolen."""
        blocks = [self._figure(), self._text(prose)]
        result = _match_captions(blocks)
        assert len(result) == 2
        assert result[0]["text"] == ""

    def test_caption_before_figure_binds(self):
        """Journals that set the legend above the panel emit
        caption-then-image; the caption is consumed the same way."""
        blocks = [self._text("Figure 2: band diagram."), self._figure()]
        result = _match_captions(blocks)
        assert len(result) == 1
        assert result[0]["type"] == "figure"
        assert result[0]["text"] == "Figure 2: band diagram."

    def test_consecutive_caption_above_pairs_bind_in_order(self):
        """td635042: in [caption, figure, caption, figure] the first
        figure's next neighbour is the SECOND figure's legend — the
        already-sitting preceding caption wins so each figure keeps
        its own. Next-wins stole it: caption1 orphaned, figure2 bare."""
        blocks = [
            self._text("Figure 1: overview."),
            self._figure(),
            self._text("Figure 2: band diagram."),
            self._figure(),
        ]
        result = _match_captions(blocks)
        assert len(result) == 2
        assert result[0]["type"] == "figure"
        assert result[0]["text"] == "Figure 1: overview."
        assert result[1]["type"] == "figure"
        assert result[1]["text"] == "Figure 2: band diagram."

    def test_surya_alt_text_kept_under_caption(self):
        """An image-only figure carries the surya VLM panel description
        as its text; binding the caption must not throw it away."""
        blocks = [
            self._figure("an SEM image of the composite surface"),
            self._text("Figure 3: micrographs."),
        ]
        result = _match_captions(blocks)
        assert result[0]["text"] == (
            "Figure 3: micrographs.\n\nan SEM image of the composite surface"
        )

    def test_page_anchor_leading_caption_still_binds(self):
        """Marker leads many blocks with ``<span id="page-N-M">``; the
        anchor precedes the legend but must not block the match."""
        blocks = [
            self._figure(),
            self._text('<span id="page-6-0"></span>**Figure 2.** Results.'),
        ]
        result = _match_captions(blocks)
        assert len(result) == 1
        assert "Figure 2." in result[0]["text"]

    def test_prose_mention_does_not_bind(self):
        """``Figure 4 shows …`` is prose, not a legend — the separator
        after the number is the discriminator."""
        blocks = [
            self._figure(),
            self._text("Figure 4 shows the XPS spectra of the samples."),
        ]
        result = _match_captions(blocks)
        assert len(result) == 2
        assert result[0]["text"] == ""

    def test_bound_caption_cannot_be_stolen(self):
        """After a caption binds to its figure, a following figure must
        not peel it off again."""
        blocks = [
            self._text("Figure 1: overview."),
            self._figure(),
            self._figure(),
        ]
        result = _match_captions(blocks)
        assert len(result) == 2
        assert result[0]["text"] == "Figure 1: overview."
        assert result[1]["text"] == ""

    def test_non_text_neighbour_never_consumed(self):
        """A heading that happens to start with a figure label is not a
        caption block — only ``text`` blocks bind."""
        blocks = [
            self._figure(),
            {"type": "section_header", "text": "Figure 1: overview."},
        ]
        result = _match_captions(blocks)
        assert len(result) == 2
        assert result[1]["type"] == "section_header"

    def test_distant_caption_does_not_bind(self):
        """A caption two blocks away is not this figure's legend."""
        blocks = [
            self._figure(),
            self._text("Plain prose in between."),
            self._text("Figure 7: spectra."),
        ]
        result = _match_captions(blocks)
        assert len(result) == 3
        assert result[0]["text"] == ""

    def test_unmatched_figure_keeps_its_text(self):
        """No caption in range → the figure block passes through
        untouched, image placeholder and all."""
        raw = '<span id="page-9-0"></span>![](_page_9_Figure_1.jpeg)'
        blocks = [self._figure(raw), self._text("Unrelated prose.")]
        result = _match_captions(blocks)
        assert result[0]["text"] == raw


class TestMergeSmallBlocks:
    """Pins the merge-forward pass.

    Two rules under test:

    1. ``section_header`` blocks absorb forward into the next non-header
       non-junk block; the merged block inherits the body's type.
    2. Adjacent same-type small blocks (text+text, list+list) merge
       within a (section_path, page) window while combined length
       stays at or under ``_MERGE_TARGET_CHARS``.

    Pass-through guarantees: junk blocks never absorb headers; tables /
    figures / equations stay standalone; per-page indices renumber after
    merging so ``node_id`` stays self-consistent.
    """

    @staticmethod
    def _b(
        btype: str,
        text: str,
        *,
        section_path: list[str] | None = None,
        page: int = 0,
        node_id: str = "00000000",
    ) -> dict[str, object]:
        return {
            "node_id": node_id,
            "page": page,
            "type": btype,
            "text": text,
            "section_path": section_path or [],
        }

    def test_section_header_absorbed_into_next_text(self):
        blocks = [
            self._b("section_header", "Methods", section_path=["Methods"]),
            self._b("text", "We used GC-MS.", section_path=["Methods"]),
        ]
        result = _merge_small_blocks(blocks, paper_id="p1")
        assert len(result) == 1
        assert result[0]["type"] == "text"
        assert result[0]["text"] == "Methods\n\nWe used GC-MS."
        assert result[0]["section_path"] == ["Methods"]

    def test_stacked_headers_absorb_together(self):
        blocks = [
            self._b("section_header", "Results", section_path=["Results"]),
            self._b(
                "section_header",
                "3.2 Yield",
                section_path=["Results", "3.2 Yield"],
            ),
            self._b(
                "text",
                "Yield was 92%.",
                section_path=["Results", "3.2 Yield"],
            ),
        ]
        result = _merge_small_blocks(blocks, paper_id="p1")
        assert len(result) == 1
        assert result[0]["text"] == "Results\n\n3.2 Yield\n\nYield was 92%."
        assert result[0]["type"] == "text"

    def test_trailing_header_kept_standalone(self):
        blocks = [
            self._b("text", "Body.", section_path=["Intro"]),
            self._b("section_header", "End", section_path=["End"]),
        ]
        result = _merge_small_blocks(blocks, paper_id="p1")
        assert len(result) == 2
        assert result[1]["type"] == "section_header"
        assert result[1]["text"] == "End"

    def test_header_above_junk_flushes_as_standalone(self):
        """Heading just before a junk block must not fold into junk."""
        blocks = [
            self._b("section_header", "Methods", section_path=["Methods"]),
            self._b(
                "junk",
                "© 2025 ...",
                section_path=["COPYRIGHT"],
            ),
            self._b("text", "Body.", section_path=["Methods"]),
        ]
        result = _merge_small_blocks(blocks, paper_id="p1")
        # Heading stays as standalone (flushed before junk).
        assert result[0]["type"] == "section_header"
        assert result[0]["text"] == "Methods"
        assert result[1]["type"] == "junk"
        # Body stays standalone — no header pending when it arrives.
        assert result[2]["type"] == "text"
        assert result[2]["text"] == "Body."

    def test_adjacent_text_blocks_merge_within_section(self):
        blocks = [
            self._b("text", "First sentence.", section_path=["Intro"]),
            self._b("text", "Second sentence.", section_path=["Intro"]),
            self._b("text", "Third sentence.", section_path=["Intro"]),
        ]
        result = _merge_small_blocks(blocks, paper_id="p1")
        assert len(result) == 1
        assert (
            result[0]["text"]
            == "First sentence.\n\nSecond sentence.\n\nThird sentence."
        )

    def test_text_does_not_merge_across_section_path(self):
        blocks = [
            self._b("text", "End of intro.", section_path=["Intro"]),
            self._b("text", "Start of methods.", section_path=["Methods"]),
        ]
        result = _merge_small_blocks(blocks, paper_id="p1")
        assert len(result) == 2

    def test_text_does_not_merge_across_page(self):
        blocks = [
            self._b("text", "Page one.", section_path=["Intro"], page=0),
            self._b("text", "Page two.", section_path=["Intro"], page=1),
        ]
        result = _merge_small_blocks(blocks, paper_id="p1")
        assert len(result) == 2

    def test_text_does_not_merge_across_type(self):
        """text + list shouldn't merge — heterogeneous grammar."""
        blocks = [
            self._b("text", "Para.", section_path=["X"]),
            self._b("list", "- item one\n- item two", section_path=["X"]),
        ]
        result = _merge_small_blocks(blocks, paper_id="p1")
        assert len(result) == 2

    def test_merge_stops_at_target_size(self):
        """Combined length must stay at or under _MERGE_TARGET_CHARS."""
        big = "x" * (_MERGE_TARGET_CHARS - 50)
        small = "y" * 100  # combined > target
        blocks = [
            self._b("text", big, section_path=["X"]),
            self._b("text", small, section_path=["X"]),
        ]
        result = _merge_small_blocks(blocks, paper_id="p1")
        assert len(result) == 2  # no merge — combined would exceed target

    def test_tables_stay_standalone(self):
        blocks = [
            self._b("section_header", "Data", section_path=["Data"]),
            self._b(
                "table",
                "| col1 | col2 |\n|---|---|\n| 1 | 2 |",
                section_path=["Data"],
            ),
            self._b("table", "| a |\n|---|\n| b |", section_path=["Data"]),
        ]
        result = _merge_small_blocks(blocks, paper_id="p1")
        # Header absorbed into first table; second table stays standalone.
        assert len(result) == 2
        assert result[0]["type"] == "table"
        assert result[0]["text"].startswith("Data\n\n| col1")
        assert result[1]["type"] == "table"

    def test_figures_absorb_headers_but_dont_merge_with_each_other(self):
        blocks = [
            self._b("section_header", "Results", section_path=["Results"]),
            self._b(
                "figure",
                "Figure 1. Yield curve.",
                section_path=["Results"],
            ),
            self._b("figure", "Figure 2. Time series.", section_path=["Results"]),
        ]
        result = _merge_small_blocks(blocks, paper_id="p1")
        assert len(result) == 2
        assert result[0]["type"] == "figure"
        assert result[0]["text"] == "Results\n\nFigure 1. Yield curve."
        assert result[1]["type"] == "figure"
        assert result[1]["text"] == "Figure 2. Time series."

    def test_node_id_renumbered_per_page_after_merge(self):
        from precis.identity import make_node_id

        blocks = [
            self._b("section_header", "H", section_path=["H"], page=0),
            self._b("text", "Body one.", section_path=["H"], page=0),
            self._b("text", "Body two.", section_path=["H"], page=0),
            self._b("text", "Body three.", section_path=["H"], page=1),
        ]
        result = _merge_small_blocks(blocks, paper_id="p1")
        # Page 0: heading + body1 + body2 → all merge to one block.
        # Page 1: body3 standalone.
        assert len(result) == 2
        assert result[0]["node_id"] == make_node_id("p1", 0, 0)
        assert result[1]["node_id"] == make_node_id("p1", 1, 0)

    def test_empty_input_returns_empty(self):
        assert _merge_small_blocks([], paper_id="p1") == []

    def test_only_headers_kept_standalone(self):
        """A page that's nothing but headings (rare) keeps every heading."""
        blocks = [
            self._b("section_header", "A", section_path=["A"]),
            self._b("section_header", "B", section_path=["B"]),
        ]
        result = _merge_small_blocks(blocks, paper_id="p1")
        assert len(result) == 2
        assert all(b["type"] == "section_header" for b in result)

    def test_no_merges_preserves_indices(self):
        """When no merge fires, node_ids match the original per-page sequence."""
        from precis.identity import make_node_id

        blocks = [
            self._b(
                "table",
                "| a |\n|---|\n| b |",
                section_path=["X"],
                page=0,
            ),
            self._b(
                "table",
                "| c |\n|---|\n| d |",
                section_path=["X"],
                page=0,
            ),
        ]
        result = _merge_small_blocks(blocks, paper_id="p1")
        assert len(result) == 2
        assert result[0]["node_id"] == make_node_id("p1", 0, 0)
        assert result[1]["node_id"] == make_node_id("p1", 0, 1)


class TestMdLinkStrip:
    def test_strip_link(self):
        text = "[Experimental study](https://example.com/article)"
        assert _MD_LINK_RE.sub(r"\1", text) == "Experimental study"

    def test_strip_multiple_links(self):
        text = "[Part one](http://a.com) and [Part two](http://b.com)"
        assert _MD_LINK_RE.sub(r"\1", text) == "Part one and Part two"

    def test_no_links_unchanged(self):
        text = "Plain heading text"
        assert _MD_LINK_RE.sub(r"\1", text) == text


# ── Chemistry / scientific corpus must round-trip unchanged ──────────


class TestCleanTextChemistryCorpus:
    """The cleanup pass MUST preserve every Unicode character that a
    chemist or physicist would actually type. This is the load-bearing
    test for the chemistry-safe ftfy config — if any of these regress,
    you're either (a) running the wrong ftfy preset or (b) accidentally
    enabled NFKC normalization, ``unescape_html``, ``uncurl_quotes``,
    or ``fix_character_width``.

    Each parametrize case is a single character / mini-fragment; we run
    them in isolation AND together so we catch interactions (e.g.
    ftfy's "is bad" heuristic occasionally false-positives on a string
    with several stacked Greek letters that are individually fine).
    """

    GREEK = ["α", "β", "γ", "δ", "ε", "Δ", "Σ", "Ω", "μ", "θ", "λ", "π"]
    ARROWS = ["→", "↔", "⇌", "⇄", "⇆", "⟶", "↑", "↓"]
    SUBSCRIPTS = ["H₂O", "CO₂", "N₂O", "Fe³⁺", "Cu²⁺", "SO₄²⁻", "PO₄³⁻"]
    SUPERSCRIPTS = ["x²", "10⁻³", "¹⁴C", "¹H", "²H NMR", "10⁻¹⁸"]
    UNITS = ["°C", "°F", "Å", "μm", "μs", "±0.5", "5 × 10⁻³", "≤2 nm"]
    MATH = ["≤", "≥", "≠", "≈", "∞", "∫", "∑", "√", "∂", "∇", "∝"]
    PRIMES = ["3′ end", "5′-OH", "RNA 3′-end", "30′ vinyl"]

    @pytest.mark.parametrize(
        "fragment",
        GREEK + ARROWS + SUBSCRIPTS + SUPERSCRIPTS + UNITS + MATH + PRIMES,
    )
    def test_individual_fragment_preserved(self, fragment: str) -> None:
        """Every character that a chemist types survives the pass."""
        assert _clean_text(fragment) == fragment, (
            f"chemistry-safe cleanup corrupted {fragment!r} → {_clean_text(fragment)!r}; "
            "check that uncurl_quotes / unescape_html / fix_character_width / "
            "normalization='NFKC' have not been re-enabled in _FTFY_CONFIG"
        )

    def test_full_chemistry_paragraph_preserved(self) -> None:
        """Realistic paragraph from a battery / catalysis paper."""
        text = (
            "The δ-MnO₂ catalyst (≥99.9%) was tested at 25 °C ± 0.5 °C. "
            "Reaction: 2H₂O → O₂ + 4H⁺ + 4e⁻. Activation energy ≈ 0.3 eV. "
            "Greek constants used: α = 0.1, β = 0.05, γ = 1.6 × 10⁻³ Å⁻¹. "
            "The 3′ end of the primer aligns with motif μ₂ (Σ symmetry)."
        )
        assert _clean_text(text) == text

    def test_html_entities_in_scientific_text_not_unescaped(self) -> None:
        """``&lt;1 nm`` must stay literal — chemists *type* HTML entities
        in size-comparator text (e.g. tabular cells "&lt;0.5 nm" copied
        from a journal article that itself escaped them). Auto-unescaping
        would silently transform a literal ``<`` into a markup-meaningful
        one and break downstream rendering."""
        text = "Pore size &lt;1 nm; defect density &gt;10¹⁸ cm⁻³."
        assert _clean_text(text) == text

    def test_smart_quotes_preserved(self) -> None:
        """Smart quotes / primes / typographic apostrophes carry semantic
        meaning in scientific text (primes for derivatives, typographer's
        quotes in journal style guides) — they must not collapse to
        ASCII."""
        text = "He showed “double‐bond character” using the 5′-flanking probe."
        assert _clean_text(text) == text


# ── Mojibake (encoding-error) sequences must be REPAIRED ─────────────


class TestCleanTextRepairsMojibake:
    """The cleanup MUST repair the byte-sequence-mojibake patterns that
    show up when a PDF was built from a UTF-8 source that got mis-decoded
    as latin-1 / cp1252 along the way. These are the most common patterns
    in the wild for academic PDFs.

    Note that ftfy.fix_text is heuristic — it only repairs when it's
    confident the input is actually mis-decoded. So we feed it
    *unambiguously-broken* fragments and check the repair, not edge
    cases where a heuristic might decline.
    """

    # Mojibake of common UTF-8 punctuation when read as cp1252:
    #
    #   U+2014 EM DASH      (UTF-8: 0xE2 0x80 0x94) → "â€" + U+201D
    #   U+2019 RSINGLE Q'   (UTF-8: 0xE2 0x80 0x99) → "â€" + U+2122
    #   U+201C LDOUBLE Q'   (UTF-8: 0xE2 0x80 0x9C) → "â€" + U+0153
    #   U+201D RDOUBLE Q'   (UTF-8: 0xE2 0x80 0x9D) → "â€" + U+009D
    #
    # We spell the broken side with explicit \uXXXX escapes so the
    # source stays ASCII-7 and a future code editor that "auto-fixes"
    # mojibake on save can't silently undo our test fixtures.
    @pytest.mark.parametrize(
        "broken,expected",
        [
            # UTF-8 read as latin-1, then re-encoded as UTF-8.
            ("\u00c3\u00a9lectrolyte", "\u00e9lectrolyte"),  # Ã© → é
            ("r\u00c3\u00a9duction", "r\u00e9duction"),
            ("\u00c3\u00b6stwald", "\u00f6stwald"),  # Ã¶ → ö
            ("M\u00c3\u00bcller", "M\u00fcller"),  # Ã¼ → ü
            ("a\u00c3\u00a7ai", "a\u00e7ai"),  # Ã§ → ç
            # Em-dash mojibake: â€" → —
            ("0.5\u00e2\u20ac\u201d1.0 nm", "0.5\u20141.0 nm"),
            # Right single-quote mojibake: â€™ → '
            (
                "the catalyst\u00e2\u20ac\u2122s surface",
                "the catalyst\u2019s surface",
            ),
            # Curly-quote pair mojibake: â€œpolaronâ€\u009d → "polaron"
            (
                "\u00e2\u20ac\u0153polaron\u00e2\u20ac\u009d",
                "\u201cpolaron\u201d",
            ),
            # Greek-letter mojibake (these are the most reliable).
            ("\u00ce\u00b1-helix", "\u03b1-helix"),  # Î± → α
            ("\u00ce\u00b2-sheet", "\u03b2-sheet"),  # Î² → β
            ("\u00ce\u201dG", "\u0394G"),  # Î" → Δ
        ],
    )
    def test_repairs_mojibake(self, broken: str, expected: str) -> None:
        result = _clean_text(broken)
        assert result == expected, (
            f"mojibake repair failed: {broken!r} → {result!r} (expected {expected!r})"
        )

    def test_lossy_replacement_left_alone_when_unguessable(self) -> None:
        """U+FFFD that ftfy can't confidently recover stays in place
        rather than being silently dropped — better to surface the
        loss than to fabricate a guess."""
        text = "stranded\ufffdcharacter here"
        result = _clean_text(text)
        # We don't require perfect repair; we just don't want crashes
        # or insertions of garbage. The character may stay as U+FFFD
        # OR be repaired — both are acceptable.
        assert "garbage" not in result
        assert "stranded" in result
        assert "character here" in result

    def test_clean_text_idempotent(self) -> None:
        """Two passes of the cleanup should be a no-op on already-clean
        text. This protects against accidentally-introduced one-shot
        rewrites (e.g. ``"x" → "x "``) that would mutate text every
        time we re-process a bundle."""
        text = (
            "δ-MnO₂ at 25 °C; reaction 2H₂O → O₂ + 4H⁺. "
            "Pore size &lt;1 nm. 3′ end aligned."
        )
        once = _clean_text(text)
        twice = _clean_text(once)
        assert once == twice


class TestCleanTextDehyphenation:
    """Gap-3 fix from the 2026-05-31 ingest pipeline audit.

    Marker output sometimes preserves the hyphenated-line-break
    artifact from PDF text extraction (``"under-\\nstanding"``).
    Soft hyphens (\\xad) were already stripped; explicit hyphens
    across newlines now collapse when both sides are lowercase so
    we don't corrupt semantically-significant compound terms
    (``"Z-scheme\\nphotocatalysis"`` and ``"Cu-MOF\\nframework"``
    stay intact because at least one side starts uppercase).
    """

    def test_simple_lowercase_join(self) -> None:
        from precis.ingest.marker import _clean_text

        result = _clean_text("under-\nstanding")
        assert "understanding" in result
        assert "under-" not in result

    def test_join_handles_indented_continuation(self) -> None:
        from precis.ingest.marker import _clean_text

        # Continuation line has leading whitespace (column wrap).
        result = _clean_text("photo-\n    catalysis")
        assert "photocatalysis" in result

    def test_preserves_chemical_compound_uppercase_after_break(self) -> None:
        from precis.ingest.marker import _clean_text

        # "Z-scheme" is a real compound term; the line break can fall
        # right after but the right side starts uppercase so we leave
        # the hyphen alone.
        result = _clean_text("Z-\nscheme")
        # Joined to "Z-scheme" — the heuristic doesn't fire because the
        # left side ends in uppercase 'Z'. Either "Z-scheme" or "Z-
        # scheme" is acceptable; we just don't want it joined as "Zscheme".
        assert "Zscheme" not in result

    def test_preserves_chemical_compound_uppercase_before_break(self) -> None:
        from precis.ingest.marker import _clean_text

        # "Cu-MOF" — right side starts uppercase.
        result = _clean_text("Cu-MOF\nframework")
        # We should not have crushed the hyphen here.
        assert "CuMOFframework" not in result
        assert "Cu-MOF" in result

    def test_paragraph_break_not_joined(self) -> None:
        from precis.ingest.marker import _clean_text

        # Blank line between is a paragraph boundary — never join.
        result = _clean_text("first paragraph ending-\n\nsecond paragraph")
        # The blank-line collapse compresses 3+ newlines to 2 but the
        # paragraph break stays a paragraph break.
        assert "ending-" in result or "ending second" not in result.replace("\n", " ")


class TestCleanTextRecordsControlChars:
    """gr228652 — the C0-control strip must not silently destroy evidence.

    For Advent-3B2 ``Adv*`` fonts with no ``/ToUnicode`` (mode "b"), a
    dropped μ/Greek glyph surfaces as U+0002 &c.; deleting it silently turns
    a detectable corruption marker into an undetectable one. The strip still
    happens (the chars are not renderable) but the count is now recorded.
    """

    def test_control_chars_still_stripped(self) -> None:
        # pa47024's stored-before-strip shape: "6 \x02m" -> "6 m".
        assert _clean_text("6 \x02m") == "6 m"

    def test_count_recorded_in_stats(self) -> None:
        stats: dict[str, int] = {}
        _clean_text("7.3 \x02m/s and 6 \x02m", control_stats=stats)
        assert stats["c0_controls_stripped"] == 2

    def test_stats_accumulate_across_calls(self) -> None:
        stats: dict[str, int] = {}
        _clean_text("a\x02b", control_stats=stats)
        _clean_text("c\x03d\x04e", control_stats=stats)
        assert stats["c0_controls_stripped"] == 3

    def test_clean_text_leaves_stats_absent_when_nothing_stripped(self) -> None:
        stats: dict[str, int] = {}
        _clean_text("perfectly clean ascii", control_stats=stats)
        assert "c0_controls_stripped" not in stats

    def test_tab_and_newline_not_counted(self) -> None:
        stats: dict[str, int] = {}
        result = _clean_text("a\tb\nc", control_stats=stats)
        assert "c0_controls_stripped" not in stats
        assert "\t" in result


class TestAssignPages:
    """``_assign_pages`` is the ingest-time TOC-anchor carry-forward guess
    behind ``chunks.page_first`` — untested since introduction until the
    paper-viewer chunk-anchoring work. These pin its documented-coarse
    behavior, not fix it: the web layer's find-first anchoring
    exists precisely because this guess can be this coarse."""

    def test_no_toc_anchors_yields_all_page_zero(self) -> None:
        # No TOC entries at all -> nothing to anchor on, so every chunk
        # gets the degenerate "page 0" guess even across a multi-page doc.
        chunks = ["intro text", "middle text", "closing text"]
        assert _assign_pages(chunks, total_pages=5, toc=[]) == [0, 0, 0]

    def test_anchors_carry_forward_between_toc_entries(self) -> None:
        # Two TOC anchors landing on chunks 1 and 4; chunks strictly
        # between an anchor and the next one inherit the *earlier*
        # anchor's page (carry-forward), not an interpolated value.
        chunks = [
            "front matter",
            "SECTION ONE heading text",
            "body paragraph one",
            "body paragraph two",
            "SECTION TWO heading text",
            "trailing text",
        ]
        toc = [
            {"title": "SECTION ONE heading text", "page_id": 2},
            {"title": "SECTION TWO heading text", "page_id": 4},
        ]
        assignments = _assign_pages(chunks, total_pages=6, toc=toc)
        assert assignments == [0, 2, 2, 2, 4, 4]


class TestStripMarginLineNumbers:
    """gr524015 — printed margin line numbers are stripped from chunk
    text when the page shows the numbering pattern, never otherwise."""

    def test_every_line_numbered_page_stripped(self):
        page = "\n".join(f"{i} body text line" for i in range(1, 41))
        assert strip_margin_line_numbers(page) == "\n".join(["body text line"] * 40)

    def test_trailing_numbers_stripped(self):
        page = "\n".join(f"body text line {i}" for i in range(1, 41))
        assert strip_margin_line_numbers(page) == "\n".join(["body text line"] * 40)

    def test_bare_number_lines_dropped(self):
        # Wrapped extraction lands the margin number on its own line.
        page = "\n".join(ln for i in range(1, 41) for ln in (str(i), "body text line"))
        out = strip_margin_line_numbers(page)
        assert out == "\n".join(["body text line"] * 40)

    def test_every_fifth_numbering_stripped(self):
        # 8 numbered lines (5,10,…,40) spread across the page.
        lines = [
            f"{5 * (i // 5 + 1)} body text line" if i % 5 == 0 else "body text line"
            for i in range(40)
        ]
        page = "\n".join(lines)
        assert strip_margin_line_numbers(page) == "\n".join(["body text line"] * 40)

    def test_five_item_numbered_list_left_alone(self):
        page = "1 alpha\n2 beta\n3 gamma\n4 delta\n5 epsilon"
        assert strip_margin_line_numbers(page) == page

    def test_table_numeric_first_column_left_alone(self):
        # A leading integer token per line, but the values are data —
        # no increasing-by-1-or-5 sequence.
        rows = [
            "12 30.5 88",
            "7 41.2 90",
            "99 10.0 12",
            "3 55.1 44",
            "88 22.4 61",
            "1 18.9 75",
            "44 9.3 20",
            "2 47.8 33",
            "10 61.0 52",
            "60 14.7 19",
        ]
        page = "header\n" + "\n".join(rows) + "\nfooter"
        assert strip_margin_line_numbers(page) == page

    def test_embedded_numbered_list_left_alone(self):
        # A contiguous numbered run that fills only a slice of a longer
        # page is a list, not a margin (the span guard).
        page = "\n".join(
            ["intro text"] * 20
            + [f"{i} item" for i in range(1, 11)]
            + ["outro text"] * 20
        )
        assert strip_margin_line_numbers(page) == page

    def test_unmatched_text_returned_unchanged(self):
        page = "plain prose\nwith several\nordinary lines of text"
        # Identity, not just equality — the raw passes through as-is.
        assert strip_margin_line_numbers(page) is page

    def test_table_of_contents_left_alone(self):
        # Dotted section numbers are not edge tokens; the trailing page
        # numbers don't form a +1/+5 run.
        page = "\n".join(
            [
                "Contents",
                "1. Introduction ........... 5",
                "2. Model .................. 12",
                "3.1 Dataset ............. 21",
                "3.2 Method .............. 29",
                "4. Results ................ 38",
                "5. Discussion ........... 44",
                "6. Related Work ......... 57",
                "7. Conclusion ........... 66",
                "Appendix A .............. 71",
            ]
        )
        assert strip_margin_line_numbers(page) == page

    def test_table_row_index_column_left_alone(self):
        # A 1..10 row index sits mid-line — the pipe columns keep the
        # index off both edges, so no line carries an edge token.
        page = "\n".join(
            ["| idx | sample | density |"]
            + [f"| {i} | sample-{i} | {i * 0.5:.2f} |" for i in range(1, 11)]
        )
        assert strip_margin_line_numbers(page) == page

    def test_reference_list_consecutive_years_left_alone(self):
        # "[n] ... 20YY" trailing years are a clean +1 run, but the run
        # spans only the list's slice of the page — the span guard.
        refs = [
            f"[{i}] Smith, A. et al. Paper title {i}. J. Chem. {2000 + i}"
            for i in range(1, 11)
        ]
        page = "\n".join(["body paragraph text"] * 30 + refs)
        assert strip_margin_line_numbers(page) == page

    def test_continuation_line_quantities_survive(self):
        # A leading 1..40 margin run with interleaved continuation
        # lines carrying quantities — only the run tokens strip.
        lines = [f"{i} body text line" for i in range(1, 41)]
        lines.insert(10, "annealed at T = 300")
        lines.insert(21, "n = 12")
        lines.insert(32, "Fig. 3")
        lines.insert(43, "300 K for 2 h")
        page = "\n".join(lines)
        out = strip_margin_line_numbers(page)
        for frag in ("annealed at T = 300", "n = 12", "Fig. 3", "300 K for 2 h"):
            assert frag in out
        assert out.count("body text line") == 40
        assert not any(
            ln.split() and ln.split()[0].isdigit()
            for ln in out.split("\n")
            if "body" in ln
        )

    def test_step_share_boundary(self):
        # 6 of 9 diffs on-step qualifies; 5 of 9 does not.
        page_hit = (
            "\n".join(f"{n} text" for n in [1, 2, 3, 4, 30, 31, 50, 51, 70, 71])
            + "\ntail one\ntail two"
        )
        assert strip_margin_line_numbers(page_hit) == "\n".join(
            ["text"] * 10 + ["tail one", "tail two"]
        )
        page_miss = (
            "\n".join(f"{n} text" for n in [1, 2, 3, 4, 30, 31, 50, 51, 70, 78])
            + "\ntail one\ntail two"
        )
        assert strip_margin_line_numbers(page_miss) == page_miss

    def test_span_share_boundary(self):
        # A numbered run spanning exactly half the page's non-empty
        # lines qualifies; just under half does not.
        page_hit = "\n".join([f"{i} text" for i in range(1, 11)] + ["plain text"] * 10)
        assert strip_margin_line_numbers(page_hit) == "\n".join(
            ["text"] * 10 + ["plain text"] * 10
        )
        page_miss = "\n".join([f"{i} text" for i in range(1, 10)] + ["plain text"] * 11)
        assert strip_margin_line_numbers(page_miss) == page_miss

    def test_blocks_strip_per_page(self):
        blocks = [
            {
                "page": 0,
                "type": "text",
                "text": "\n".join(f"{i} body text line" for i in range(1, 21)),
            },
            {
                "page": 1,
                "type": "text",
                "text": "1 alpha\n2 beta\n3 gamma",
            },
        ]
        out = _strip_margin_line_numbers_blocks(blocks)
        assert out[0]["text"] == "\n".join(["body text line"] * 20)
        # Page 1 has no numbering pattern — untouched.
        assert out[1]["text"] == "1 alpha\n2 beta\n3 gamma"

    def test_fitz_fallback_chunk_text_stripped(self, tmp_path: Path) -> None:
        fitz = pytest.importorskip("fitz")
        doc = fitz.open()
        page = doc.new_page()
        y = 72.0
        for i in range(1, 41):
            # Lines stay distinct after margin stripping: 40 identical lines
            # are degenerate content the OCR-loop guard drops (gr772145).
            page.insert_text((72, y), f"{i} body text line {i}", fontsize=12)
            y += 15.0
        pdf = tmp_path / "numbered.pdf"
        doc.save(str(pdf))
        doc.close()

        blocks = _fitz_fallback(pdf, "paper1")
        assert blocks
        assert all(
            not (ln.split() and ln.split()[0].isdigit())
            for b in blocks
            for ln in str(b["text"]).split("\n")
        )


class TestFitzPageTextsCleanup:
    """gr772145 review: ``_fitz_page_texts`` keeps real PDF block
    boundaries as blank separators; the page-cleanup heuristics must not
    count those separators."""

    def test_running_lines_window_skips_block_separators(self) -> None:
        """A three-block page header: with a blank separator after every
        block, the third header line fell outside the first/last-three
        window and survived. Candidates are the first/last three
        non-blank lines."""
        pages = [
            (
                i,
                "Journal of Examples\n\nVolume 12 Issue 3\n\n"
                "Proceedings header\n\n"
                f"Body {i} first sentence here.\n"
                f"Body {i} second sentence here.\n"
                f"Body {i} third sentence here.\n"
                f"Body {i} fourth sentence here.",
            )
            for i in range(3)
        ]
        out = dict(_strip_running_lines(pages, 3))
        text = "\n".join(out.values())
        assert "Journal of Examples" not in text
        assert "Volume 12 Issue 3" not in text
        assert "Proceedings header" not in text
        assert "Body 0 first sentence here." in text

    def test_blank_separators_do_not_inflate_margin_span(self) -> None:
        """Twenty lines, each a separate block: eight consecutive
        numbered lines sat on raw indices 15 apart because of the blank
        separators while ``non_empty`` counted 20, so the span check
        passed and a numbered list was stripped as margin numbering. The
        span counts non-blank lines only."""
        numbered = [
            f"{n} list item {w} text"
            for n, w in enumerate(
                [
                    "alpha",
                    "beta",
                    "gamma",
                    "delta",
                    "epsilon",
                    "zeta",
                    "eta",
                    "theta",
                ],
                start=1,
            )
        ]
        lines = (
            [f"Opening body sentence {i} of this page." for i in range(6)]
            + numbered
            + [f"Closing body sentence {i} of this page." for i in range(6)]
        )
        page = "\n\n".join(lines)
        assert strip_margin_line_numbers(page) == page

    def test_real_pdf_three_block_header_stripped(self, tmp_path: Path) -> None:
        """Real-PDF regression: each header line is its own text block
        (wide vertical gaps), so the joined page text puts blank
        separators between them — under the raw first/last-three window
        the third header line survived."""
        fitz = pytest.importorskip("fitz")
        doc = fitz.open()
        for page_no in range(3):
            page = doc.new_page()
            page.insert_text((72, 40), "Journal of Examples", fontsize=9)
            page.insert_text((72, 70), "Volume 12 Issue 3", fontsize=9)
            page.insert_text((72, 100), "Proceedings header", fontsize=9)
            y = 150.0
            for i in range(4):
                page.insert_text(
                    (72, y),
                    f"Page {page_no} body sentence {i} of distinct wording.",
                    fontsize=12,
                )
                y += 15.0
        pdf = tmp_path / "header.pdf"
        doc.save(str(pdf))
        doc.close()

        page_texts, _pages, _title = _fitz_page_texts(pdf, preserve_blocks=True)
        text = "\n".join(t for _n, t in page_texts)
        assert "Journal of Examples" not in text
        assert "Volume 12 Issue 3" not in text
        assert "Proceedings header" not in text
        assert "Page 0 body sentence 0" in text

    def test_real_pdf_numbered_list_not_margin_numbered(self, tmp_path: Path) -> None:
        """Real-PDF regression: 20 one-line text blocks (wide vertical
        gaps make each its own block), eight consecutive of them
        numbered — a list inside the page, not edge-to-edge margin
        numbering. Blank separators must not widen the run's span."""
        fitz = pytest.importorskip("fitz")
        doc = fitz.open()
        page = doc.new_page(height=1400)
        lines = [f"Opening body sentence {i} of this page." for i in range(6)]
        lines += [
            f"{n} list item {w} text"
            for n, w in enumerate(
                [
                    "alpha",
                    "beta",
                    "gamma",
                    "delta",
                    "epsilon",
                    "zeta",
                    "eta",
                    "theta",
                ],
                start=1,
            )
        ]
        lines += [f"Closing body sentence {i} of this page." for i in range(6)]
        y = 60.0
        for ln in lines:
            page.insert_text((72, y), ln, fontsize=12)
            y += 55.0
        pdf = tmp_path / "numbered-list.pdf"
        doc.save(str(pdf))
        doc.close()

        page_texts, _pages, _title = _fitz_page_texts(pdf, preserve_blocks=True)
        text = page_texts[0][1]
        for n in range(1, 9):
            assert f"{n} list item" in text


class TestFitzFallbackOcrLoops:
    """gr772145: the fitz fallback's OCR-loop guard at real block
    granularity — a condemned stutter block must never take healthy
    neighbouring blocks down with it."""

    def test_strips_duplicated_content_stream(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr772145: a duplicated content stream repeats text verbatim on
        every copy; the fallback must drop the loop, not store it."""
        unit = "Heanwhile STATE is the sum of the systems of the systems"
        page = (
            "Intro text.\n\n"
            + " ".join([unit] * 4)
            + "\n\nReal conclusion text follows here."
        )
        monkeypatch.setattr(
            "precis.ingest.marker._fitz_page_texts",
            lambda pdf, *, preserve_blocks: ([(0, page)], 1, None),
        )
        blocks = _fitz_fallback(Path("x.pdf"), "paper1")
        text = "\n".join(str(b["text"]) for b in blocks)
        assert "Heanwhile" not in text
        assert "Real conclusion text follows here." in text

    def test_drops_stutter_block_keeps_neighbours(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr772145 review: a stutter block between valid blocks. The whole
        page fits one split_text chunk, so condemning the merged chunk
        would delete the valid text too; per-block filtering drops only
        the stutter."""
        stutter = "Heanwhile STATE is the sum of " + " of the systems" * 12
        page = "Intro text.\n\n" + stutter + "\n\nReal conclusion text follows here."
        monkeypatch.setattr(
            "precis.ingest.marker._fitz_page_texts",
            lambda pdf, *, preserve_blocks: ([(0, page)], 1, None),
        )
        blocks = _fitz_fallback(Path("x.pdf"), "paper1")
        text = "\n".join(str(b["text"]) for b in blocks)
        assert "systems" not in text
        assert "Intro text." in text
        assert "Real conclusion text follows here." in text

    def test_cross_block_loop_keeps_neighbouring_heading(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        unit = "Conclusions from the second trial are reported below"
        page = "\n\n".join([unit] * 3 + ["Conclusions"])
        monkeypatch.setattr(
            "precis.ingest.marker._fitz_page_texts",
            lambda pdf, *, preserve_blocks: ([(0, page)], 1, None),
        )

        blocks = _fitz_fallback(Path("x.pdf"), "paper1")
        text = "\n".join(str(block["text"]) for block in blocks)
        assert text.splitlines().count("Conclusions") == 1
        assert unit not in text

    def test_plain_pdf_text_keeps_original_line_breaks(self) -> None:
        fitz = pytest.importorskip("fitz")
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_text((72, 72), "First block.")
            page.insert_text((72, 140), "Second block.")
            pdf = doc.tobytes()

        assert extract_pdf_text(pdf) == ("First block.\nSecond block.", None)

    def test_real_pdf_stutter_block_dropped_neighbours_kept(
        self, tmp_path: Path
    ) -> None:
        """gr772145 review: real-PDF regression, no mocked page text.

        Plain ``get_text()`` separates distinct PDF blocks with single
        newlines, so the old blank-line split handed intro + stutter +
        conclusion to the loop stripper as ONE paragraph; the stutter,
        covering over half the words, condemned all three. Block-boundary
        extraction (``get_text("blocks")``) drops only the stutter block.
        """
        fitz = pytest.importorskip("fitz")
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text(
            (72, 72), "Intro text survives the stutter filter.", fontsize=12
        )
        stutter = "Heanwhile STATE is the sum of " + " of the systems" * 12
        page.insert_textbox(fitz.Rect(72, 100, 540, 400), stutter, fontsize=12)
        page.insert_text((72, 420), "Real conclusion text follows here.", fontsize=12)
        pdf = tmp_path / "stutter.pdf"
        doc.save(str(pdf))
        doc.close()

        blocks = _fitz_fallback(pdf, "paper1")
        text = "\n".join(str(b["text"]) for b in blocks)
        assert "systems" not in text
        assert "Intro text survives the stutter filter." in text
        assert "Real conclusion text follows here." in text
