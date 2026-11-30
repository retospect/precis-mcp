"""The narration layer — draft → voice score (speakable text + per-chunk
voice/lang from meta + the pronunciation lexicon). Pure, no TTS."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from precis.draft.narrate import (
    apply_lexicon,
    close_sentence,
    load_personal_lexicon,
    markdown_blocks,
    markdown_segments,
    render_narration,
    resolve_lexicon,
    speakable,
    speakable_markdown,
    split_by_script,
)
from precis.tts.voices import lang_for_voice


class _RefMeta:
    def __init__(self, meta: dict[str, Any]) -> None:
        self.meta = meta


@dataclass
class _Chunk:
    chunk_kind: str
    text: str
    meta: dict[str, Any] = field(default_factory=dict)


class _Store:
    drafts = property(
        lambda self: self
    )  # sub-store facade shim (see conftest FakeStore)

    def __init__(self, chunks: list[_Chunk]) -> None:
        self._chunks = chunks

    def reading_order(self, _ref_id: int) -> list[_Chunk]:
        return self._chunks


class _Ref:
    id = 1


# ── speakable() ──────────────────────────────────────────────────────


def test_speakable_strips_handles_math_and_markdown():
    raw = "See [pc12] and [[dc4]]. The **rate** is $$k = A e^{-E/RT}$$ per `run`."
    out = speakable(raw)
    assert "[pc12]" not in out and "[[dc4]]" not in out
    assert "$$" not in out and "equation" in out
    assert "**" not in out and "rate" in out
    assert "`" not in out and "run" in out


def test_speakable_strips_finding_and_paper_citation_handles():
    # gr372774: the audio reader must never speak inline [fi<id>]/[pc<id>]/
    # [pa<id>] citation notation, including adjacent runs, and must not
    # leave a doubled space behind — while unrelated bracket text survives.
    raw = "Results [fi349172][fi349170] agree with [pc456] and [pa789], per [note]."
    out = speakable(raw)
    assert "[fi349172]" not in out and "[fi349170]" not in out
    assert "[pc456]" not in out and "[pa789]" not in out
    assert "  " not in out
    assert out == "Results agree with and , per [note]."


def test_speakable_display_link_keeps_anchor_text():
    # gr415941: the reading brief's cluster links ride the ``[text](target)``
    # display-link form — the page carries the link, the ear hears only the
    # anchor (the thread name), never the URL or the brackets.
    assert (
        speakable("the [azobenzene photoswitch](/clusters?scope=paper&path=4.7) thread")
        == "the azobenzene photoswitch thread"
    )


def test_speakable_collapses_whitespace():
    assert speakable("a   b\n\nc") == "a b c"


def test_speakable_strips_latex_artifacts():
    # LaTeX line-break \\ and sup/sub carets leak into real drafts.
    assert speakable(r"Nanotubes\\ to sp^2 carbon") == "Nanotubes to sp2 carbon"


def test_speakable_strips_lone_backslashes():
    # A single stray backslash (control-space, escaped char, leaked macro) is
    # otherwise voiced as the word "backslash" (the boxel-review report).
    assert speakable(r"generated \ to") == "generated to"
    assert speakable(r"the \gamma factor") == "the gamma factor"
    assert speakable(r"about 50\% done") == "about 50 % done"
    assert "\\" not in speakable(r"a \ b \\ c \x")


# ── lexicon ──────────────────────────────────────────────────────────


def test_lexicon_respells_whole_words_case_insensitive():
    lex = {"precis": "pray-see", "arXiv": "archive"}
    out = apply_lexicon("Precis indexes arXiv preprints.", lex)
    assert "pray-see" in out and "archive" in out
    # whole-word only — 'precise' must not be touched
    assert apply_lexicon("precisely", lex) == "precisely"


def test_lexicon_none_is_noop():
    assert apply_lexicon("hello", None) == "hello"


# ── two-level lexicon (personal base + per-draft override) ───────────


def test_resolve_lexicon_merges_draft_over_personal():
    ref = _RefMeta({"pronunciation": {"precis": "PRAY-see", "boxel": "box-ell"}})
    personal = {"precis": "pree-sis", "arXiv": "archive"}
    merged = resolve_lexicon(ref, personal=personal)
    assert merged["precis"] == "PRAY-see"  # draft wins over personal
    assert merged["arXiv"] == "archive"  # personal carries through
    assert merged["boxel"] == "box-ell"  # draft-only entry


def test_resolve_lexicon_handles_missing_and_bad_meta():
    assert resolve_lexicon(_RefMeta({}), personal={"a": "b"}) == {"a": "b"}
    assert resolve_lexicon(_RefMeta({"pronunciation": "oops"}), personal={}) == {}
    assert resolve_lexicon(_RefMeta({}), personal=None) == {}


def test_load_personal_lexicon(tmp_path, monkeypatch):
    monkeypatch.delenv("PRECIS_LEXICON_FILE", raising=False)
    assert load_personal_lexicon() == {}  # unset
    f = tmp_path / "lex.json"
    f.write_text('{"precis": "pray-see"}', encoding="utf-8")
    assert load_personal_lexicon(str(f)) == {"precis": "pray-see"}
    assert load_personal_lexicon(str(tmp_path / "nope.json")) == {}  # missing
    bad = tmp_path / "bad.json"
    bad.write_text("not json", encoding="utf-8")
    assert load_personal_lexicon(str(bad)) == {}  # malformed


# ── render_narration() ───────────────────────────────────────────────


def test_per_chunk_voice_and_lang_win_over_defaults():
    store = _Store(
        [
            _Chunk("paragraph", "Default narrator here."),
            _Chunk("paragraph", "British bit.", {"voice": "bf_emma", "lang": "en-gb"}),
        ]
    )
    segs = render_narration(
        store, _Ref(), default_voice="af_heart", default_lang="en-us"
    )
    assert len(segs) == 2
    assert (segs[0].voice, segs[0].lang) == ("af_heart", "en-us")
    assert (segs[1].voice, segs[1].lang) == ("bf_emma", "en-gb")


def test_skips_structural_and_empty_chunks():
    store = _Store(
        [
            _Chunk("figure", "Figure 1 caption"),
            _Chunk("table", "| a | b |"),
            _Chunk("paragraph", "  [pc9]  "),  # nothing speakable after strip
            _Chunk("heading", "Introduction"),
            _Chunk("paragraph", "Real prose."),
        ]
    )
    segs = render_narration(
        store, _Ref(), default_voice="af_heart", default_lang="en-us"
    )
    kinds = [(s.kind, s.text) for s in segs]
    assert kinds == [("heading", "Introduction"), ("paragraph", "Real prose.")]


def test_render_narration_drops_unspeakable_chunk():
    # A "---" chunk (draft horizontal-rule paragraph) has nothing speakable
    # after markup stripping — regression for the cast_audio crash-loop.
    store = _Store(
        [
            _Chunk("paragraph", "First para."),
            _Chunk("paragraph", "---"),
            _Chunk("paragraph", "Second para."),
        ]
    )
    segs = render_narration(
        store, _Ref(), default_voice="af_heart", default_lang="en-us"
    )
    assert [s.text for s in segs] == ["First para.", "Second para."]


def test_lexicon_applied_during_render():
    store = _Store([_Chunk("paragraph", "precis rocks")])
    segs = render_narration(
        store,
        _Ref(),
        default_voice="af_heart",
        default_lang="en-us",
        lexicon={"precis": "pray-see"},
    )
    assert segs[0].text == "pray-see rocks"


# --- markdown prose path (the news-briefing producer, not draft chunks) ---


def test_speakable_markdown_strips_links_urls_and_markers():
    # A markdown link reads as its anchor text; the URL is dropped.
    assert speakable_markdown("[Fed holds rates](https://x.com/a)") == "Fed holds rates"
    # Heading + list markers gone; bare URL dropped.
    assert speakable_markdown("## United States") == "United States"
    assert speakable_markdown("- a bullet point") == "a bullet point"
    # bare URL dropped, whitespace collapsed by speakable()
    assert speakable_markdown("see https://example.com/x now") == "see now"


def test_markdown_segments_splits_blocks_and_flags_headings():
    text = (
        "## Top stories\n\n"
        "[Rates held](https://x/a) steady today.\n\n"
        "- [Chip deal](https://x/b) closes.\n\n"
        "## United States\n\n"
        "**Worth watching**: the vote."
    )
    segs = markdown_segments(text, voice="af_heart", lang="en-us")
    kinds = [s.kind for s in segs]
    assert kinds == ["heading", "para", "item", "heading", "para"]
    assert segs[0].text == "Top stories"
    assert segs[1].text == "Rates held steady today."
    assert segs[2].text == "Chip deal closes."
    assert segs[4].text == "Worth watching: the vote."
    # Single voice throughout (no per-chunk meta on prose).
    assert all(s.voice == "af_heart" and s.lang == "en-us" for s in segs)


def test_markdown_segments_applies_lexicon_and_drops_empties():
    text = "## precis\n\n\n\nplain"
    segs = markdown_segments(
        text, voice="af_heart", lang="en-us", lexicon={"precis": "pray-see"}
    )
    assert [s.text for s in segs] == ["pray-see", "plain"]


def test_markdown_segments_drops_horizontal_rule():
    # A "---" block has nothing speakable after markup stripping — it used to
    # survive as its own segment and crash Kokoro (np.concatenate on zero
    # phoneme batches). Regression for the cast_audio crash-loop.
    text = "First para.\n\n---\n\nSecond para."
    segs = markdown_segments(text, voice="af_heart", lang="en-us")
    assert [s.text for s in segs] == ["First para.", "Second para."]


def test_markdown_segments_one_segment_per_list_item_with_terminal_period():
    # The morning-brief wire: a lead-in line glued to a bullet list whose
    # headline items carry no terminal punctuation. Collapsed into one block
    # the voice ran "…UN General Assembly The US will allow…" straight
    # through; now each item is its own segment (so the stitcher's silence
    # lands between them) and ends in a period (so the voice drops).
    text = (
        "**What the government is actually doing:**\n"
        "- [Visas denied to Palestinian officials](https://x/a) ahead of the "
        "UN General Assembly\n"
        "- [The US will allow an Iran delegation](https://x/b) to attend\n"
        "- Courts: [a sentence was handed down](https://x/c), and "
        "[another](https://x/d) too.\n"
        "  a continuation line stays with its item\n"
        "3. Numbered items split the same way"
    )
    segs = markdown_segments(text, voice="af_heart", lang="en-us")
    assert [s.kind for s in segs] == ["para", "item", "item", "item", "item"]
    assert [s.text for s in segs] == [
        "What the government is actually doing:",
        "Visas denied to Palestinian officials ahead of the U N General Assembly.",
        "The U S will allow an Iran delegation to attend.",
        "Courts: a sentence was handed down, and another too. "
        "a continuation line stays with its item.",
        "Numbered items split the same way.",
    ]


def test_markdown_blocks_plain_paragraphs_unchanged():
    # No list lines → the block is one para, exactly as before; a paragraph
    # without terminal punctuation is NOT re-punctuated (only items are).
    assert markdown_blocks("plain para\nhard-wrapped line") == [
        ("para", "plain para\nhard-wrapped line")
    ]
    segs = markdown_segments("no period here", voice="af_heart", lang="en-us")
    assert [s.text for s in segs] == ["no period here"]


def test_close_sentence():
    assert close_sentence("ends on a word") == "ends on a word."
    assert close_sentence("ends on a digit 42") == "ends on a digit 42."
    assert close_sentence("rates held at 3.75%") == "rates held at 3.75%."
    assert close_sentence('their "friend at the White House"') == (
        'their "friend at the White House".'
    )
    assert close_sentence("already closed.") == "already closed."
    assert close_sentence("a question?") == "a question?"
    assert close_sentence("a lead-in:") == "a lead-in:"
    assert close_sentence("trailing comma,") == "trailing comma,"
    assert close_sentence("an ellipsis…") == "an ellipsis…"
    assert close_sentence("  padded  ") == "padded."
    assert close_sentence("") == ""
    # A CJK span closes with the ideographic full stop, not a Latin period.
    assert close_sentence("こんにちは") == "こんにちは。"


def test_markdown_segments_keeps_cjk_only_block():
    # A CJK-only block has letters/digits (via \w) and must survive the filter.
    segs = markdown_segments("こんにちは", voice="af_heart", lang="en-us")
    assert len(segs) == 1
    assert segs[0].text == "こんにちは"


# ── mixed-script narration (the "unknown Japanese character" fix) ─────


def test_split_by_script_noop_for_pure_latin():
    # Pure English is a single unchanged base span — byte-identical to today.
    out = split_by_script("the cat sleeps", base_voice="af_heart", base_lang="en-us")
    assert out == [("the cat sleeps", "af_heart", "en-us")]


def test_split_by_script_routes_kana_to_japanese():
    # Kana inside an English span → its own ja segment (jf_alpha); the English
    # keeps the base voice. This is the fix: espeak-en never sees the kana.
    out = split_by_script(
        "the word for cat is 猫 in Japanese",
        base_voice="af_heart",
        base_lang="en-us",
    )
    # Han-only 猫 with the default cjk_lang=ja → ja.
    assert ("猫", "jf_alpha", "ja") in out
    assert out[0] == ("the word for cat is", "af_heart", "en-us")
    assert all(lang in {"en-us", "ja"} for _t, _v, lang in out)


def test_split_by_script_kana_is_japanese_even_with_chinese_default():
    # A kana run is unambiguously Japanese regardless of the CJK-lang default.
    out = split_by_script(
        "say ねこ now",
        base_voice="af_heart",
        base_lang="en-us",
        cjk_voice="zf_xiaoxiao",
        cjk_lang="cmn",
    )
    assert ("ねこ", "jf_alpha", "ja") in out


def test_split_by_script_han_only_follows_cjk_default():
    # Han-only (no kana) routes to the configured default — Chinese here.
    out = split_by_script(
        "the character 猫 means cat",
        base_voice="af_heart",
        base_lang="en-us",
        cjk_voice="zf_xiaoxiao",
        cjk_lang="cmn",
    )
    assert ("猫", "zf_xiaoxiao", "cmn") in out


def test_split_by_script_lang_only_derives_matching_voice():
    # Regression: a chunk sets only cjk_lang='cmn' (no cjk_voice). The voice
    # must be derived from the lang (zf_xiaoxiao), NOT the Japanese default —
    # else Han spans get a Japanese voice tagged Chinese (garbage / synth fail).
    out = split_by_script(
        "the character 猫 means cat",
        base_voice="af_heart",
        base_lang="en-us",
        cjk_lang="cmn",
    )
    assert ("猫", "zf_xiaoxiao", "cmn") in out
    # Every CJK span's voice speaks its tagged language (the invariant).
    for _t, v, ln in out:
        if ln != "en-us":
            assert lang_for_voice(v) == ln


def test_split_by_script_voice_only_derives_matching_lang():
    # Symmetric: only cjk_voice set → lang derived from the voice, not the
    # Japanese default lang.
    out = split_by_script(
        "the character 猫 means cat",
        base_voice="af_heart",
        base_lang="en-us",
        cjk_voice="zf_xiaoxiao",
    )
    assert ("猫", "zf_xiaoxiao", "cmn") in out


def test_split_by_script_reconciles_mismatched_pair():
    # An incoherent explicit pair (a Japanese voice tagged Chinese) is
    # reconciled so voice and lang agree — lang wins, its default voice
    # replaces the mismatch, rather than emitting a garbage pair.
    out = split_by_script(
        "the character 猫 means cat",
        base_voice="af_heart",
        base_lang="en-us",
        cjk_voice="jf_alpha",
        cjk_lang="cmn",
    )
    han = [(t, v, ln) for t, v, ln in out if ln == "cmn"]
    assert han and all(lang_for_voice(v) == "cmn" for _t, v, _ln in han)


def test_split_by_script_kana_voice_overridable_in_chinese_block():
    # A kana run inside a Chinese-default block used to be forced to the
    # hardcoded jf_alpha; kana_voice now overrides it (gripe 161851 #1).
    out = split_by_script(
        "猫 は ねこ です",
        base_voice="af_heart",
        base_lang="en-us",
        cjk_voice="zf_xiaoxiao",
        cjk_lang="cmn",
        kana_voice="jf_nezumi",
    )
    assert any(v == "jf_nezumi" and ln == "ja" for _t, v, ln in out)
    # Han-only spans still follow the Chinese default.
    assert any(v == "zf_xiaoxiao" and ln == "cmn" for _t, v, ln in out)


def test_split_by_script_folds_fullwidth_ascii_to_base_voice():
    # Fullwidth ASCII (Ａ-Ｚ / ０-９) is Latin — read by the base voice, folded
    # to ASCII, not handed to a CJK voice (gripe 161851 #1).
    out = split_by_script(
        "モデル ＧＰＴ－４ です",
        base_voice="af_heart",
        base_lang="en-us",
        cjk_lang="ja",
        cjk_voice="jf_alpha",
    )
    base = [(t, v, ln) for t, v, ln in out if v == "af_heart"]
    assert base, out
    folded = " ".join(t for t, _v, _ln in base)
    assert "GPT-4" in folded  # ＧＰＴ－４ folded to ASCII


def test_split_by_script_routes_bopomofo_to_cjk():
    # Bopomofo (U+3100–312F) sat in the gap between the old kana and Han ranges
    # and leaked to the base espeak voice; it now routes to the CJK voice.
    out = split_by_script(
        "read ㄅㄆㄇ now",
        base_voice="af_heart",
        base_lang="en-us",
        cjk_voice="zf_xiaoxiao",
        cjk_lang="cmn",
    )
    assert any("ㄅㄆㄇ" in t and ln == "cmn" for t, _v, ln in out)


def test_render_narration_lang_only_meta_derives_voice():
    # End-to-end: a Chinese draft chunk sets only meta.cjk_lang='cmn'.
    store = _Store([_Chunk("paragraph", "hello 世界", {"cjk_lang": "cmn"})])
    segs = render_narration(
        store, _Ref(), default_voice="af_heart", default_lang="en-us"
    )
    triples = [(s.text, s.voice, s.lang) for s in segs]
    assert ("世界", "zf_xiaoxiao", "cmn") in triples


def test_markdown_segments_splits_mixed_block_natively():
    # A vocab-drill line: English prompt then the Japanese answer, one block.
    segs = markdown_segments("cat is ねこ", voice="af_heart", lang="en-us")
    langs = [(s.text, s.voice, s.lang) for s in segs]
    assert ("cat is", "af_heart", "en-us") in langs
    assert ("ねこ", "jf_alpha", "ja") in langs


def test_render_narration_verbalizes_numbers_in_english_segments():
    # A draft chunk keeps the numeral on the page; the narrated segment
    # spells it out (the Kokoro/espeak mispronunciation fix).
    store = _Store([_Chunk("paragraph", "It shipped 1,000 units.")])
    segs = render_narration(
        store, _Ref(), default_voice="af_heart", default_lang="en-us"
    )
    assert segs[0].text == "It shipped one thousand units."


def test_render_narration_leaves_japanese_segment_digits_alone():
    # A Japanese span must not be run through English number words — the
    # verbalize step is applied per-segment, after the language is known
    # (here via an explicit per-chunk lang override, mirroring
    # test_per_chunk_voice_and_lang_win_over_defaults above).
    store = _Store([_Chunk("paragraph", "1,000", {"voice": "jf_alpha", "lang": "ja"})])
    segs = render_narration(
        store, _Ref(), default_voice="af_heart", default_lang="en-us"
    )
    assert (segs[0].text, segs[0].voice, segs[0].lang) == ("1,000", "jf_alpha", "ja")


def test_render_narration_splits_mixed_chunk_and_respects_meta_cjk():
    store = _Store(
        [
            _Chunk(
                "paragraph",
                "hello 世界",
                {"cjk_lang": "cmn", "cjk_voice": "zf_xiaoxiao"},
            ),
        ]
    )
    segs = render_narration(
        store, _Ref(), default_voice="af_heart", default_lang="en-us"
    )
    triples = [(s.text, s.voice, s.lang) for s in segs]
    assert ("hello", "af_heart", "en-us") in triples
    # Han-only 世界 follows the chunk's cjk meta override.
    assert ("世界", "zf_xiaoxiao", "cmn") in triples


def test_markdown_segments_threads_episode_date():
    from datetime import date

    segs = markdown_segments(
        "The DFT run finished today.",
        voice="af_heart",
        lang="en-us",
        episode_date=date(2026, 10, 11),
    )
    assert segs[0].text == "The D F T run finished on Sunday the eleventh of October."


def test_speakable_strips_single_bracket_finding_handles() -> None:
    out = speakable("Copper rule holds [fi349173] and more [fi1][fi2] here.")
    assert "fi" not in out
    assert "[" not in out
    assert "  " not in out
    assert out == "Copper rule holds and more here."


def test_render_narration_uses_compound_cache_and_lexicon() -> None:
    class CachedStore(_Store):
        def narration_chem_synonyms(
            self, text: str
        ) -> dict[tuple[str, str], list[str]]:
            assert text == "Try 2-acetyloxybenzoic acid and 67-64-1 in water."
            return {("2-acetyloxybenzoic acid", "name"): ["50-78-2", "Aspirin"]}

    store = CachedStore(
        [
            _Chunk("para", "Try **2-acetyloxybenzoic acid** and 67-64-1 in H2O."),
        ]
    )
    segments = render_narration(
        store,
        _Ref(),
        default_voice="af_heart",
        default_lang="en-us",
        lexicon={"H2O": "water"},
    )
    assert segments[0].text == "Try aspirin and acetone in water."


# ── gr690199 C: math_speech {skip, brief, full} ───────────────────────────


class TestMathSpeech:
    def test_brief_speaks_inline_math(self) -> None:
        from precis.draft.narrate import speakable

        out = speakable("Rate $x^2$ doubles and $e^{-E/RT}$ shrinks.")
        assert "x squared" in out
        assert "to the power of minus E over RT" in out
        assert "$" not in out

    def test_brief_speaks_display_math_with_equation_cue(self) -> None:
        from precis.draft.narrate import speakable

        out = speakable("The law: $$\\frac{a}{b} = \\sqrt{n}$$ holds.")
        assert "equation" in out
        assert "a over b" in out
        assert "square root of n" in out

    def test_skip_keeps_the_old_cue_and_drops_inline(self) -> None:
        from precis.draft.narrate import speakable

        out = speakable("Rate $$k = A e^{-x}$$ and inline $x^2$.", math_speech="skip")
        assert "equation" in out
        assert "squared" not in out  # inline math dropped, as before
        assert "equals" not in out  # display content not spoken

    def test_full_speaks_structure_verbosely(self) -> None:
        from precis.draft.narrate import speakable

        out = speakable("See $\\frac{a}{b}$ and $(x+1)^n$.", math_speech="full")
        assert "the fraction with numerator a and denominator b" in out
        assert "open parenthesis" in out
        assert "to the power of n" in out  # full: caret never idiomized

    def test_operators_greek_and_accents(self) -> None:
        from precis.draft.narrate import _speak_math

        out = _speak_math(
            r"\alpha + \beta \leq \gamma_1 \Rightarrow \vec{v} \cdot \hat{n}",
            "brief",
        )
        assert "alpha plus beta" in out
        assert "less than or equal to" in out
        assert "gamma sub 1" in out
        assert "implies" in out
        assert "vector v" in out
        assert "n hat" in out
        assert "\\" not in out and "$" not in out

    def test_big_operators_carry_their_limits(self) -> None:
        from precis.draft.narrate import _speak_math

        out = _speak_math(r"\sum_{i=1}^{n} i", "brief")
        assert "the sum from i equals 1 to n of" in out
        out = _speak_math(r"\int_0^\infty f", "brief")
        assert "the integral from 0 to infinity of" in out

    def test_render_narration_honours_chunk_meta_override(self, store: Any) -> None:
        """A per-chunk ``meta.math_speech='skip'`` beats the draft default —
        the author-override lane (v1 rides the meta pattern)."""
        import precis.draft.narrate as narrate

        ref = store.insert_ref(
            kind="draft", slug="math-speech-skip", title="math draft"
        )
        store.drafts.add_chunks(
            ref_id=ref.id,
            chunk_kind="paragraph",
            text="Inline $x^2$ here.",
            split=False,
            meta={"math_speech": "skip"},
        )
        segs = narrate.render_narration(
            store, ref, default_voice="v", default_lang="en-us"
        )
        assert segs
        assert "squared" not in segs[0].text  # the override skipped the math

    def test_render_narration_brief_by_default(self, store: Any) -> None:
        import precis.draft.narrate as narrate

        ref = store.insert_ref(
            kind="draft", slug="math-speech-brief", title="math draft"
        )
        store.drafts.add_chunks(
            ref_id=ref.id,
            chunk_kind="paragraph",
            text="Inline $x^2$ here.",
            split=False,
        )
        segs = narrate.render_narration(
            store, ref, default_voice="v", default_lang="en-us"
        )
        assert "squared" in segs[0].text  # brief is the default mode

    def test_lexicon_override_wins_per_equation(self, store: Any) -> None:
        """The pronunciation-lexicon pattern, per equation: a lexicon entry
        keyed by the RAW TeX names the expression as the author wrote it,
        and the override beats the heuristic for BOTH inline and display
        spans (gr690199 C review: the lexicon ran after TeX conversion and
        could never match the original)."""
        import precis.draft.narrate as narrate

        lexicon = {
            "e^{-E/RT}": "the Arrhenius factor",
            "\\frac{a}{b} = c": "the ratio of a to b, namely c",
        }
        ref = store.insert_ref(kind="draft", slug="math-lexicon", title="math draft")
        store.drafts.add_chunks(
            ref_id=ref.id,
            chunk_kind="paragraph",
            text="Rate $e^{-E/RT}$ doubles. The law $$\\frac{a}{b} = c$$ holds.",
            split=False,
        )
        segs = narrate.render_narration(
            store,
            ref,
            default_voice="v",
            default_lang="en-us",
            lexicon=lexicon,
        )
        text = segs[0].text
        assert "the Arrhenius factor" in text
        assert "the ratio of a to b, namely c" in text
        assert "to the power of" not in text  # heuristic never ran for these
        assert "$" not in text

    def test_lexicon_override_normalizes_whitespace(self) -> None:
        """The key matches the expression whitespace-normalized — a wrapped
        source line may space it differently from the lexicon entry."""
        from precis.draft.narrate import speakable

        out = speakable(
            "Rate $e^{ -E/RT }$ doubles.",
            lexicon={"e^{-E/RT}": "the Arrhenius factor"},
        )
        assert "the Arrhenius factor" in out
        assert "to the power of" not in out


def test_escaped_dollars_are_prose_not_math() -> None:
    """``\\$5 ... \\$10`` is money (the exporters' escape), never a math span."""
    from precis.draft.narrate import speakable

    for mode in ("skip", "brief", "full"):
        out = speakable(r"It rose from \$5 to \$10 overall.", math_speech=mode)
        assert out == "It rose from $5 to $10 overall.", (mode, out)
    # Real math beside escaped money still speaks.
    mixed = speakable(r"Costs \$5 and $x^2$ grows.", math_speech="brief")
    assert "$5" in mixed and "$x" not in mixed


def test_math_speech_fraction_with_braced_exponent() -> None:
    from precis.draft.narrate import speakable

    expression = r"$\frac{x^{2}}{y}$"
    assert speakable(expression, math_speech="brief") == "x squared over y"
    assert speakable(expression, math_speech="full") == (
        "the fraction with numerator x to the power of 2 and denominator y"
    )


def test_frac_over_formatted_operand_keeps_the_division() -> None:
    from precis.draft.narrate import speakable

    for mode in ("brief", "full"):
        out = speakable(r"Rate $\frac{1}{\mathrm{RT}}$ falls.", math_speech=mode)
        assert "frac " not in out and "\\" not in out
        assert "RT" in out
        assert "over" in out or "denominator" in out


def test_frac_over_accented_operand_keeps_the_division() -> None:
    """``\\frac{\\hat{x}}{y}`` — the accent's braces must unfold before the
    fraction grammar runs, else the whole command degrades to the spoken
    token "frac" and the division is lost in BOTH modes."""
    from precis.draft.narrate import speakable

    brief = speakable(r"Rate $\frac{\hat{x}}{y}$ holds.", math_speech="brief")
    assert brief == "Rate x hat over y holds."
    full = speakable(r"Rate $\frac{\hat{x}}{y}$ holds.", math_speech="full")
    assert "the fraction with numerator x hat and denominator y" in full
