"""Offline checks for derive summaries and the router's chat transport."""

from __future__ import annotations

import urllib.error
from email.message import Message
from typing import Any

import pytest

from precis.derive.summary_prompt import (
    EmptySummaryError,
    _Claimed,
    _reject_reason,
    build_messages,
    parse_summary,
)
from precis.utils.llm.local_client import LlmClient, LlmConfig

# --------------------------------------------------------------------------
# fakes
# --------------------------------------------------------------------------


class _FakeTransport:
    def __init__(self, content: str, *, total_tokens: int | None = 42) -> None:
        self.content = content
        self.total_tokens = total_tokens
        self.calls: list[dict[str, Any]] = []

    def post_json(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        headers: dict[str, str],
        timeout: float,
    ) -> dict[str, Any]:
        self.calls.append({"url": url, "payload": payload, "headers": headers})
        usage = (
            {"total_tokens": self.total_tokens} if self.total_tokens is not None else {}
        )
        return {
            "choices": [{"message": {"content": self.content}}],
            "usage": usage,
        }


def _claim_row(chunk_id: int = 1, ref_id: int = 7) -> tuple[Any, ...]:
    # Match the context assembled for a stored paper chunk.
    return (
        chunk_id,
        ref_id,
        0,
        "paragraph",
        "We synthesized MOF-5 and measured a band gap of 3.5 eV.",
        ["Results"],
        ["mof-5", "band gap"],
        ["3.5 eV"],
        "paper",
        "A study of MOF-5",
    )


# --------------------------------------------------------------------------
# prompt assembly
# --------------------------------------------------------------------------


def test_build_messages_stable_prefix_first() -> None:
    claim = _Claimed(*_claim_row())
    msgs = build_messages(claim, doc_card="Title: A study of MOF-5\nAbstract: ...")
    assert [m["role"] for m in msgs] == ["system", "user"]
    system, user = msgs[0]["content"], msgs[1]["content"]
    # Stable content (instructions + doc header) is in the system turn.
    assert "BRIEF:" in system and "DETAIL:" in system
    assert "A study of MOF-5" in system
    # Per-chunk volatile content (passage + section/keywords/numerics) last.
    assert "Section: Results" in user
    assert "3.5 eV" in user
    assert "band gap of 3.5 eV" in user


def test_build_messages_falls_back_to_title_without_card() -> None:
    claim = _Claimed(*_claim_row())
    msgs = build_messages(claim, doc_card="")
    assert "Title: A study of MOF-5" in msgs[0]["content"]


def test_build_messages_detail_is_additive_contract() -> None:
    """The prompt instructs DETAIL to add only what BRIEF omits and never
    repeat it — the no-duplication contract the reader relies on (BRIEF
    alone, or BRIEF+DETAIL, never DETAIL alone)."""
    system = build_messages(_Claimed(*_claim_row()), doc_card="")[0]["content"]
    assert "appended to BRIEF" in system
    assert "never repeat" in system
    assert "NOT already in BRIEF" in system


def test_build_messages_non_prose_tag_rule() -> None:
    """Non-prose chunks (tables, coordinate dumps, copyright/masthead) get a
    short parenthetical tag instead of a hallucinated summary."""
    system = build_messages(_Claimed(*_claim_row()), doc_card="")[0]["content"]
    assert "set BRIEF to a short" in system  # the rule
    assert "(tabular data)" in system  # demonstrated by example
    assert "(publication metadata)" in system


def test_build_messages_instruction_prefix_is_kind_independent() -> None:
    """The doc kind lives in the per-doc context line, not the instruction
    block — so the cache-hot prefix is byte-identical across paper/patent/conv
    and stays warm on a llama.cpp slot across document switches."""
    paper = _Claimed(*_claim_row())  # ref_kind = "paper"
    conv_fields = list(_claim_row())
    conv_fields[8] = "conv"  # the ref_kind slot
    conv = _Claimed(*conv_fields)

    sys_paper = build_messages(paper, doc_card="")[0]["content"]
    sys_conv = build_messages(conv, doc_card="")[0]["content"]

    marker = "--- Document for context"
    # Everything before the per-doc context divider is identical.
    assert sys_paper.split(marker)[0] == sys_conv.split(marker)[0]
    # The kind appears only in the per-doc context line, after the divider.
    assert "(a scientific paper;" in sys_paper
    assert "(a conversation;" in sys_conv


# --------------------------------------------------------------------------
# parser
# --------------------------------------------------------------------------


def test_parse_summary_labeled() -> None:
    out = parse_summary(
        "BRIEF: synthesis of MOF-5\nDETAIL: band gap 3.5 eV, measured optically."
    )
    assert out == "synthesis of MOF-5\n\nband gap 3.5 eV, measured optically."


def test_parse_summary_multiline_detail() -> None:
    out = parse_summary("BRIEF: a\nDETAIL: one.\ntwo.")
    assert out == "a\n\none. two."


def test_parse_summary_unlabeled_kept_as_brief() -> None:
    assert parse_summary("just a plain summary") == "just a plain summary"


def test_parse_summary_detail_only_promotes_first_sentence() -> None:
    out = parse_summary("DETAIL: first thing. second thing.")
    assert out.startswith("first thing")


def test_parse_summary_empty_raises() -> None:
    with pytest.raises(EmptySummaryError):
        parse_summary("   ")


def test_parse_summary_sanitizes_nul_and_lone_surrogate() -> None:
    """NUL bytes (psycopg rejects them in text params) and lone UTF-16
    surrogates (fail UTF-8 encoding at send time) are scrubbed from model
    output — one poison character used to abort the whole batch write."""
    out = parse_summary("BRIEF: a\x00b\nDETAIL: c\ud800d.")
    assert "\x00" not in out
    out.encode("utf-8")  # no lone surrogate left — encodable as sent to PG
    assert out == "ab\n\nc?d."


def test_parse_summary_all_nul_raises_not_blank() -> None:
    """Output that is nothing but poison bytes sanitizes to empty and raises
    before anything can be stored."""
    with pytest.raises(ValueError):
        parse_summary("\x00\x00")


# --------------------------------------------------------------------------
# client
# --------------------------------------------------------------------------


def test_client_complete_parses_choice_and_usage() -> None:
    t = _FakeTransport("BRIEF: x\nDETAIL: y.", total_tokens=99)
    client = LlmClient(LlmConfig(model="summarizer"), transport=t)
    res = client.complete([{"role": "user", "content": "hi"}])
    assert res.text == "BRIEF: x\nDETAIL: y."
    assert res.total_tokens == 99
    # Wire: posts to /chat/completions with the configured model.
    assert t.calls[0]["url"].endswith("/v1/chat/completions")
    assert t.calls[0]["payload"]["model"] == "summarizer"


class _NullContentTransport:
    """A backend that returns HTTP 200 with null / empty / omitted content —
    the reasoning-only or truncated shape a thinking model (z-ai/glm-4.7-flash)
    produces when its whole token budget goes to reasoning."""

    def __init__(self, message: dict[str, Any]) -> None:
        self.message = message

    def post_json(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        headers: dict[str, str],
        timeout: float,
    ) -> dict[str, Any]:
        return {"choices": [{"message": self.message}], "usage": {}}


@pytest.mark.parametrize(
    "message",
    [
        {"content": None},  # explicit null
        {"reasoning": "thought hard, emitted nothing"},  # content omitted
    ],
)
def test_client_complete_null_content_normalizes_to_empty(
    message: dict[str, Any],
) -> None:
    """Null / omitted content normalizes to "" — NOT the old ``str(None)`` =
    "None". Regression for the glm-4.7-flash silent failure: a 200 with no
    content used to become a 4-char "None" that slipped past every empty-check
    (parse_summary saw a non-blank string; classify's JSON extract choked on
    it) and failed silently while ``errored`` stayed false. As "" it flows into
    each caller's existing empty-handling (EmptySummaryError / no-value).
    """
    client = LlmClient(
        LlmConfig(model="summarizer"), transport=_NullContentTransport(message)
    )
    res = client.complete([{"role": "user", "content": "hi"}])
    assert res.text == ""


# --------------------------------------------------------------------------
# transport (real urllib wrapper — HTTPError body capture)
# --------------------------------------------------------------------------


def test_urllib_transport_folds_400_body_into_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 400 from the upstream (e.g. OpenRouter rejecting `reasoning.enabled`
    on some providers) discards its response body if `urlopen`'s HTTPError is
    let through unhandled — the real rejection reason then never reaches
    `llm_call_log.error`. `_UrllibTransport.post_json` must read and fold that
    body into the re-raised error's message, while keeping it a
    `urllib.error.HTTPError` with the SAME `.code` so
    `router._is_unavailability` still classifies a 400 as `paused=False`
    (semantic, not transient) — see `tests/test_llm_router.py::
    test_is_unavailability_table`."""
    import io

    from precis.utils.llm import openai_tools as mod

    body = b'{"error":{"message":"reasoning.enabled is not supported by upstream provider"}}'

    def _fake_urlopen(req: Any, timeout: float) -> Any:
        raise urllib.error.HTTPError(
            "http://x/v1/chat/completions",
            400,
            "Bad Request",
            Message(),
            io.BytesIO(body),
        )

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)

    transport = mod._UrllibTransport()
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        transport.post_json(
            "http://x/v1/chat/completions",
            {"model": "m"},
            headers={},
            timeout=1.0,
        )

    exc = excinfo.value
    assert exc.code == 400
    assert "reasoning.enabled is not supported" in str(exc)


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------


def test_config_from_env_overrides() -> None:
    cfg = LlmConfig.from_env(
        {
            "PRECIS_SUMMARIZE_MODEL": "reasoner-alt",
            "PRECIS_SUMMARIZE_MAX_TOKENS": "300",
        }
    )
    assert cfg.model == "reasoner-alt"
    assert cfg.max_tokens == 300


# --------------------------------------------------------------------------
# output-contract post-check (gr338215 — leaked chain-of-thought)
# --------------------------------------------------------------------------

#: The verbatim leaked-reasoning summary from gr338215.
_LEAKED_REASONING = (
    "at most 15 words, self-contained gist in one clause. Something like: "
    '"boxel platform lacks purification and separation, so yields and '
    'stereochemistry suffer" - count words: boxel(1) platform(2)... Good, '
    "11 words."
)


def test_reject_reason_catches_verbatim_gripe_example() -> None:
    assert _reject_reason(_LEAKED_REASONING) is not None


def test_reject_reason_tally_pattern_alone() -> None:
    """The digit-parenthesis tally regex alone is enough to trip the check,
    independent of the instruction-echo substrings."""
    reason = _reject_reason("boxel(1) platform(2) purification(3) suffer(4)")
    assert reason == "digit-parenthesis tally pattern"


def test_reject_reason_accepts_clean_candidate() -> None:
    clean = (
        "cobalt catalyst triples proton-reduction turnover over palladium\n\n"
        "12,000 h⁻¹ at 80 °C in acidic acetonitrile."
    )
    assert _reject_reason(clean) is None


def test_reject_reason_quote_wrapped_gist() -> None:
    assert _reject_reason('"the whole gist wrapped in quotes"\n\ndetail.') is not None


def test_reject_reason_grossly_over_length() -> None:
    long_brief = " ".join(f"word{i}" for i in range(40))
    assert _reject_reason(long_brief) is not None


# ── the truncated verbatim copy (1,057 such rows on prod, all ok) ──


_TRUNCATED_CHUNK = (
    "That said, the new theoretical work that came in overnight is directly "
    "on point for the adsorption question, and it changes the ordering."
)


def test_reject_reason_catches_a_prefix_cut_mid_sentence() -> None:
    cut = "That said, the new theoretical work that came in overnight is directly"

    reason = _reject_reason(cut, _TRUNCATED_CHUNK)

    assert reason == "verbatim prefix of the chunk, cut mid-sentence"


def test_reject_reason_ignores_the_prefix_case_without_the_chunk() -> None:
    """The check is opt-in on ``chunk_text`` — callers that have no source
    text keep the old behaviour rather than guessing."""
    cut = "That said, the new theoretical work that came in overnight is directly"

    assert _reject_reason(cut) is None


def test_reject_reason_accepts_a_promoted_first_sentence() -> None:
    """A prefix that ends on a full stop is a legitimate gist, not a cut —
    promoting a short chunk's first sentence is what parse_summary does."""
    chunk = "Cobalt triples turnover. The mechanism is unclear at low pH."

    assert _reject_reason("Cobalt triples turnover.", chunk) is None


def test_reject_reason_ignores_a_short_coincidental_prefix() -> None:
    assert _reject_reason("Cobalt", "Cobalt catalysis review") is None


# ── the identifier + mid-sentence scratchpad checks (2026-10-13 audit) ──


def test_reject_reason_invented_arxiv_id() -> None:
    """A gist naming an arXiv id absent from the chunk text is refused,
    and the reason names the offending id."""
    gist = "CNT hot-electron transistor demonstrated\n\nsee arXiv:2301.12345."
    reason = _reject_reason(gist, "We built a carbon nanotube device.")
    assert reason is not None
    assert "2301.12345" in reason


def test_reject_reason_keeps_arxiv_id_present_in_source() -> None:
    gist = "preprint result\n\narXiv:2301.12345, section 3."
    assert _reject_reason(gist, "As shown in arXiv:2301.12345 v2, the…") is None


def test_reject_reason_invented_doi() -> None:
    gist = "Science article on CNT circuits\n\ndoi: 10.1126/science.abd1234."
    assert _reject_reason(gist, "We built CNT circuits.") is not None


def test_reject_reason_identifier_resolves_via_cited_ref() -> None:
    """An id the chunk text omits is still fine when a ref the chunk cites
    carries it (or the chunk's own ref does — a masthead gloss)."""
    gist = "the paper's own DOI\n\n10.1021/nn400447b."
    cited = frozenset({"doi:10.1021/nn400447b"})
    assert _reject_reason(gist, "metal-graphene hybrid.", cited_ids=cited) is None


def test_reject_reason_doi_prose_closer_not_glued() -> None:
    """gr658687 review: an unmatched ``)`` closing prose around a DOI is
    typesetting, not identifier — ``(10.1234/abc)—a result`` used to
    match ``10.1234/abc)—a`` wholesale, an id neither the chunk text
    nor cited_ids carries, so a verifiable DOI was refused."""
    gist = "a cited result\n\n(10.1234/abc)—a result worth citing."
    cited = frozenset({"doi:10.1234/abc"})
    assert _reject_reason(gist, "unrelated chunk text.", cited_ids=cited) is None


def test_reject_reason_doi_balanced_parens_kept() -> None:
    """The legitimate suffix shape that motivated admitting parens at
    all: ``10.53469/jrse.2026.08(03).19`` must extract whole so it can
    verify against chunk text / cited_ids."""
    gist = "the journal's DOI scheme\n\n10.53469/jrse.2026.08(03).19 appeared."
    cited = frozenset({"doi:10.53469/jrse.2026.08(03).19"})
    assert _reject_reason(gist, "unrelated chunk text.", cited_ids=cited) is None


def test_reject_reason_mid_sentence_let_me_draft() -> None:
    """The prod leak shape: reasoning after sentence-final punctuation."""
    gist = (
        "on/off ratio 10⁴ at 1 V gate; NOT, NAND, NOR gates. "
        "BRIEF must not include things DETAIL repeats. Let me draft:"
    )
    assert _reject_reason(gist) is not None


def test_reject_reason_specifics_not_in_brief_echo() -> None:
    gist = "CNT\n\nadds specifics not in BRIEF: on/off ratio 10⁴ at 1 V gate."
    assert _reject_reason(gist) is not None


def test_reject_reason_check_word_count_leak() -> None:
    gist = "boxel size trade-offs\n\n≈1 nm unit cells. Check BRIEF word count:"
    assert _reject_reason(gist) is not None


def test_reject_reason_ignores_caps_acronym_in_list() -> None:
    """A bare all-caps BRIEF in an acronym list is content, not meta-talk."""
    gist = "lists acronyms used in the manuscript\n\nincludes AUC, BRIEF, CNN, EER."
    assert _reject_reason(gist) is None


def test_reject_reason_ignores_lowercase_brief_colon() -> None:
    gist = "the argument compressed\n\nin brief: position bandwidth dominates."
    assert _reject_reason(gist) is None


# ── gr478547: reasoning preambles / prompt echoes / numbered lists ──


@pytest.mark.parametrize(
    "leak",
    [
        "Let me analyze this passage. It's about cobalt catalysts.",
        "I'll summarize: cobalt catalyst triples turnover.",
        "Okay, the passage describes a cobalt catalyst.",
        "First, identify the topic.\n\nThen compress it.",
        '"validation confirms CSI robust" — that\'s 11 words.',
        "cobalt catalyst triples turnover\n\nwords: 5",
        "1. The passage is about cobalt.\n2. Keep it short.\n3. Done.",
        'cobalt catalyst\n\nsmooth layer. Keep BRIEF ≤15 words. "smooth layer',
        "cobalt catalyst triples turnover Keep BRIEF short",
        "BRIEF: cobalt catalyst\nDETAIL: x BRIEF: again",
        "cobalt catalyst triples turnover\n\nLet me check the word count.",
    ],
)
def test_reject_reason_catches_reasoning_and_prompt_leaks(leak: str) -> None:
    assert _reject_reason(leak) is not None


def test_reject_reason_caps_total_length() -> None:
    long_detail = "cobalt catalyst\n\n" + ", ".join(f"fragment{i}" for i in range(200))
    assert "chars" in (_reject_reason(long_detail) or "")


@pytest.mark.parametrize(
    "clean",
    [
        "First-principles DFT screening of cobalt catalysts\n\nB3LYP, 12 systems.",
        "Sure-footed turnover claim in acidic acetonitrile\n\n80 °C.",
        "cobalt catalyst triples turnover\n\nReported at pH 2; unstable above 80 °C.",
        # False positives from the 2026-10-11 prod dry run of gist-cleanup.
        "erratum corrects RuO2(110) stability study under oxygen pressure",
        "Co(101) has lowest water-dissociation barrier, weaker for N2 models",
        "door-to-door survey of Parkinson's in rural Bolivia\n\n10(1):19-27.",
        "bootstrap samples match stick-breaking samples from DP(n, F̂)",
        "gap closes for x ≤ 0.3\n\nvalid for T <= 40 K.",
        "self-contained microfluidic device\n\nat most 3 layers bonded.",
        "Analyzing grain boundaries by EBSD\n\n12 samples.",
        # Second dry run (2026-10-11): algorithm steps and keyword lists.
        "step 3 selects reaction via KMC, evolves system, repeats",
        "methanol C–H bond breaking controls rate\n\nstep 8 irreversible.",
        "DFT error small on eV scale\n\nKeywords: density-functional, benchmark.",
        "DFT error small on eV scale\n\nkey words: DFT, benchmark.",
        # Third dry run (2026-10-11): word-prefix and casual-phrase hits.
        "HMMs generate DNA sequences via state paths",
        "wait for fire to die down before closing flue",
        "porous carbon behaves something like a sponge for Li ions",
        # Fourth dry run (2026-10-11): enumerations, maths, content "words".
        "two exercises involve breath retention\n\nfirst: 30 breaths; second: holds.",
        "concept needs two abilities\n\nfirst, representation; second, systematicity.",
        "SAXS confirms b.c.c.\n\npeaks at 1, sqrt(2), sqrt(3), 2, sqrt(5).",
        "tokenized models miscount words and letters",
        "chunk is a tuple\n\nbrainish words: <p, t> pointers to dictionary entries.",
    ],
)
def test_reject_reason_does_not_overfire_on_clean_gists(clean: str) -> None:
    assert _reject_reason(clean) is None
