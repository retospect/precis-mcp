"""Shared llm-v1 prompt, parsing and output contract, without storage."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from precis.identity import clean_doi
from precis.utils.prompt import (
    AssemblyContext,
    Layer,
    LiteLLMAdapter,
    Module,
    Profile,
    assemble,
)

#: Fraction of digit characters above which a chunk is a data table or
#: coordinate dump, not prose. The model can only hallucinate meaning from
#: these (it grabs a random cell and calls it a "time"), so the pass tags them
#: with ``NUMERIC_DUMP_TAG`` instead of calling the LLM. Checked in Python
#: (``_is_numeric_dump``) after the claim — doing it as a ``regexp_replace`` in
#: the claim SQL made the claim ~74s/batch (a regexp over ~1M un-summarized
#: rows that can't be indexed).
MAX_DIGIT_FRACTION = 0.5


#: Gloss written for a numeric/coordinate dump (mirrors the prompt's non-prose
#: tag rule, but skips the LLM call entirely).
NUMERIC_DUMP_TAG = "(tabular data)"


#: How many words/sentences the two parts should target. Enforced by
#: the prompt, not the parser (the model occasionally overshoots; we
#: keep what it returns rather than truncating mid-sentence).
_BRIEF_MAX_WORDS = 15


# ---------------------------------------------------------------------------
# Claim
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Claimed:
    chunk_id: int
    ref_id: int
    ord: int
    chunk_kind: str
    text: str
    section_path: list[str]
    keywords: list[str] | None
    numerics: list[str]
    ref_kind: str
    title: str
    #: Normalised ``kind:value`` identifiers the gist may legitimately
    #: carry without appearing in the chunk text — the chunk's own ref's
    #: identifiers plus those of refs the chunk (or its ref) cites via
    #: ``links``. Populated in the claim phase by
    #: :func:`fetch_cited_identifiers`.
    cited_ids: frozenset[str] = frozenset()


# ---------------------------------------------------------------------------
# Prompt — stable content first (cache-hot), per-chunk specifics last
# ---------------------------------------------------------------------------


def _kind_noun(ref_kind: str) -> str:
    return {
        "paper": "scientific paper",
        "patent": "patent",
        "conv": "conversation",
    }.get(ref_kind, "document")


#: Layer 1 — the fixed instruction block. Byte-identical for *every* chunk
#: in the corpus (no per-doc/per-chunk interpolation beyond the compile-time
#: ``_BRIEF_MAX_WORDS``), so it stays KV-cache-hot on a llama.cpp slot even
#: across document switches. The document *kind* is deliberately NOT here (it
#: lives in the doc-header, layer 2) so this prefix never changes between a
#: paper, a patent and a conversation. A CACHED module (helper).
_INSTRUCTION_BLOCK = (
    "You summarize a single passage from a larger document, "
    "as a navigation gloss.\n"
    "Output EXACTLY two lines and nothing else: no reasoning, no drafts, "
    "no restating or verifying these instructions, no word count — just "
    "the two final lines.\n"
    f"BRIEF: <a self-contained gist in one clause, at most {_BRIEF_MAX_WORDS} words>\n"
    "DETAIL: <1-3 terse fragments adding specifics NOT already in BRIEF — "
    "quantities, named entities, method, caveats>\n"
    "DETAIL is always shown appended to BRIEF, never on its own, so it "
    "must read as a continuation and never repeat anything in BRIEF.\n"
    "Be faithful — never invent facts. Write both lines telegraphically: "
    "plain, no preamble, no markdown, and drop leading articles and "
    "pronouns. Spell out abbreviations when standard and unambiguous (keep "
    "unit/element symbols, DNA, pH); never reuse source-only labels. Put a "
    "space between a number and its unit and reproduce quantities verbatim.\n"
    "If the passage is not prose — a data table, coordinate dump, reference "
    "list, or copyright/masthead boilerplate — set BRIEF to a short "
    "parenthetical tag naming it (e.g. (tabular data), (atomic coordinates), "
    "(copyright notice), (publication metadata), (reference list)) and leave "
    "DETAIL empty.\n"
    "Never name an external paper identifier (arXiv id, DOI, PMID) unless "
    "it appears verbatim in the passage."
)


#: Layer 1 — the seven few-shot BRIEF/DETAIL pairs (style only). A CACHED
#: module; kept verbatim.
_EXAMPLES_BLOCK = (
    "Seven examples (style only — do NOT summarize these):\n"
    "PASSAGE: We synthesized a cobalt complex bearing pendant amine groups "
    "and tested it for proton reduction in acidic acetonitrile. Cyclic "
    "voltammetry and controlled-potential electrolysis gave a turnover "
    "frequency of 12,000 h⁻¹ at 80 °C, roughly threefold the Pd benchmark "
    "under identical conditions, with full activity retained over 200 cycles.\n"
    "BRIEF: cobalt catalyst triples proton-reduction turnover over palladium, "
    "stable to 200 cycles\n"
    "DETAIL: 12,000 h⁻¹ at 80 °C in acidic acetonitrile; rate credited to "
    "pendant-amine proton relays.\n\n"
    "PASSAGE: Reviewing the quarter, we argue the budget shortfall stems "
    "from the Q3 hiring freeze rather than weaker sales. Revenue held flat "
    "against forecast — the top line in Table 2 is essentially unchanged — "
    "so the gap must originate on the cost side.\n"
    "BRIEF: attributes the budget shortfall to the Q3 hiring freeze, not "
    "weaker sales\n"
    "DETAIL: flat revenue vs forecast (unchanged top line, Table 2); gap is "
    "cost-side.\n\n"
    "PASSAGE: Contrary to our hypothesis, daily supplementation produced no "
    "significant change in composite cognitive scores relative to placebo "
    "(p = 0.42). We caution that the trial was underpowered, enrolling only "
    "38 participants, and ran for just eight weeks.\n"
    "BRIEF: supplementation gave no cognitive benefit over placebo, against "
    "the hypothesis\n"
    "DETAIL: non-significant (p = 0.42); underpowered at 38 participants, "
    "eight-week trial.\n\n"
    "PASSAGE: Immediately after collection, samples were flash-frozen in "
    "liquid nitrogen within 30 s to halt metabolic activity, then moved to "
    "long-term storage at −80 °C. Aliquots were thawed on ice only once, "
    "just before analysis, to avoid freeze–thaw degradation.\n"
    "BRIEF: samples flash-frozen then cold-stored to preserve them until "
    "analysis\n"
    "DETAIL: liquid nitrogen within 30 s of collection; stored at −80 °C; "
    "thawed on ice once.\n\n"
    "PASSAGE: Throughout this paper we define resilience as the capacity of "
    "a system to absorb disturbance and reorganize while undergoing change, "
    "so as to still retain essentially the same function, structure, "
    "identity, and feedbacks — departing from engineering notions of return "
    "time to a single equilibrium.\n"
    "BRIEF: defines resilience as absorbing disturbance while keeping core "
    "function\n"
    "DETAIL: also reorganizes yet retains structure, identity, feedbacks; "
    "rejects single-equilibrium view.\n\n"
    "PASSAGE: 4822.296 273.86 10489.05 295511.5 [8,8] 54514 241665 491010 "
    "41.07 354.3621 4309522 6228.624 352.84 13601.7 384269.5 [9,9] 68598 "
    "304587 618714 51.14 443.5323 5437062\n"
    "BRIEF: (tabular data)\n"
    "DETAIL:\n\n"
    "PASSAGE: Nature Energy February 2022 Copyright 2022 The Author(s), "
    "under exclusive licence to Springer Nature Limited. All Rights "
    "Reserved. Section: Pg. 130-143; Vol. 7; No. 2; ISSN: 2058-7546\n"
    "BRIEF: (publication metadata)\n"
    "DETAIL:"
)


def _doc_header_block(ctx: AssemblyContext) -> str:
    """Layer 2 — the per-document header (kind noun + card).

    Constant within a ref, varies between refs. It rides the CACHED
    (``system``) group with the instruction/examples because it is stable
    across a document's chunk-ticks and forms the KV-cache prefix llama.cpp
    reuses; the kind lives *here* (not in layer 1) so layer 1 never
    changes between paper/patent/conv (Shot 2)."""
    claim: _Claimed = ctx.extras["claim"]
    doc_card: str = ctx.extras["doc_card"]
    noun = ctx.extras.get("summary_noun") or _kind_noun(claim.ref_kind)
    header = doc_card.strip() or f"Title: {claim.title}".strip()
    return (
        f"--- Document for context (a {noun}; do not summarize this header) ---\n"
        f"{header}"
    )


def _passage_block(ctx: AssemblyContext) -> str:
    """Layer 3 — the volatile per-chunk material (the ``user`` turn).

    Section path + keywords + quantities + the passage itself. A VARIABLE
    module — the only part that changes chunk-to-chunk within a document."""
    claim: _Claimed = ctx.extras["claim"]
    parts: list[str] = []
    if claim.section_path:
        parts.append("Section: " + " › ".join(claim.section_path))
    if claim.keywords:
        parts.append("Keywords: " + ", ".join(claim.keywords))
    if claim.numerics:
        parts.append("Quantities: " + ", ".join(claim.numerics[:20]))
    prefix = ("\n".join(parts) + "\n\n") if parts else ""
    return f"{prefix}Passage to summarize:\n{claim.text}"


#: The summarizer prompt as an ordered module list (Shot 2).
#: CACHED (→ ``system``): instruction + examples + doc-header, most-stable
#: first for llama.cpp longest-prefix reuse. VARIABLE (→ ``user``): the
#: per-chunk passage block. The :class:`LiteLLMAdapter` packages them.
_SUMMARIZER_MODULES: list[Module] = [
    Module(
        id="summarizer.instruction",
        layer=Layer.CACHED,
        build=lambda _ctx: _INSTRUCTION_BLOCK,
    ),
    Module(
        id="summarizer.examples",
        layer=Layer.CACHED,
        build=lambda _ctx: _EXAMPLES_BLOCK,
    ),
    Module(
        id="summarizer.doc_header",
        layer=Layer.CACHED,
        build=_doc_header_block,
    ),
    Module(
        id="summarizer.passage",
        layer=Layer.VARIABLE,
        build=_passage_block,
    ),
]


def build_messages(
    claim: _Claimed, *, doc_card: str, summary_noun: str | None = None
) -> list[dict[str, str]]:
    """Assemble the chat messages for one chunk.

    Delegates to the shared prompt assembler + :class:`LiteLLMAdapter`:
    :data:`_SUMMARIZER_MODULES` is resolved into layer-tagged blocks and
    the adapter packages them into the ``[system, user]`` OpenAI shape the
    :class:`LlmClient` posts. This reproduces — byte-for-byte — the
    hand-rolled prompt it replaces:

    1. **instruction** (CACHED) — byte-identical for *every* chunk;
    2. **examples** (CACHED) — the seven few-shot pairs;
    3. **doc-header** (CACHED) — kind + card, constant within a ref;
    4. **passage** (VARIABLE) — the per-chunk ``user`` tail.

    The three CACHED blocks form the stable ``system`` prefix (llama.cpp
    KV-cache reuse across a document's chunks); only the VARIABLE passage
    changes between chunks. The document *kind* lives in the doc-header,
    not the instruction, so the layer-1 prefix never changes between a
    paper, a patent and a conversation.
    """
    ctx = AssemblyContext(
        store=None,
        ref_id=claim.ref_id,
        model="summarizer",
        profile=Profile.HELPER,
        extras={"claim": claim, "doc_card": doc_card, "summary_noun": summary_noun},
    )
    return LiteLLMAdapter.render(assemble(_SUMMARIZER_MODULES, ctx))


def _sanitize_model_text(text: str) -> str:
    """Strip characters Postgres rejects from model output.

    psycopg refuses NUL (``\\x00``) in text parameters, and a lone UTF-16
    surrogate (a backend truncating mid-astral-char can emit one) fails UTF-8
    encoding at send time. Either used to abort the write — and, pre
    per-chunk transactions, roll back the whole batch. Cheap fast-path: a
    clean string costs one substring scan + one encode.
    """
    if "\x00" in text:
        text = text.replace("\x00", "")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = text.encode("utf-8", "replace").decode("utf-8")
    return text


class EmptySummaryError(ValueError):
    """The model returned no parseable summary text.

    A *model miss*, not a code bug: the free local ``summarizer`` returns a
    blank/unparseable completion for a sizable fraction of chunks. Raised as a
    distinct type so the pass can record the miss (for the retry cap) without
    logging a per-chunk ERROR traceback — that floods the log surface (7k/day
    on the agent host) and reads as "on fire" on /status when the pass is in fact
    working (successes land alongside the misses).
    """


def parse_summary(text: str) -> str:
    """Normalize the model output to ``"<brief>\\n\\n<detail>"``.

    Tolerant of casing and of the model omitting one label. If neither
    label is present we keep the whole thing as the brief (better than
    dropping a faithful-but-unlabelled summary). Raises ``EmptySummaryError``
    on empty output so the pass marks it failed rather than storing a blank.
    Output is sanitized (``_sanitize_model_text``) so it is always safely
    writable.
    """
    raw = _sanitize_model_text(text or "").strip()
    if not raw:
        raise EmptySummaryError("empty summary")
    brief = ""
    detail = ""
    for line in raw.splitlines():
        stripped = line.strip()
        low = stripped.lower()
        if low.startswith("brief:"):
            brief = stripped[len("brief:") :].strip()
        elif low.startswith("detail:"):
            detail = stripped[len("detail:") :].strip()
        elif detail:
            detail = f"{detail} {stripped}".strip()
    if not brief and not detail:
        return raw
    if not brief:  # label drift — promote first sentence of detail
        brief = detail.split(". ", 1)[0]
    return f"{brief}\n\n{detail}".strip()


# ---------------------------------------------------------------------------
# Output-contract post-check (output contract)
# ---------------------------------------------------------------------------
#
# output contract: the shared reasoning-capable backend occasionally bleeds its
# chain-of-thought about the *instructions* into ``content`` instead of (or
# alongside) the actual BRIEF/DETAIL answer — e.g. a stored summary of "at
# most 15 words, self-contained gist in one clause. Something like: \"…\" -
# count words: boxel(1) platform(2)... Good, 11 words." No literal
# self-verification instruction was found in ``_INSTRUCTION_BLOCK`` (it never
# asks the model to count or double-check anything) — the leak reads as an
# infra-level reasoning/content split failure on the backend, not a specific
# prompt phrase, so ``_INSTRUCTION_BLOCK`` above was hardened with an
# explicit "no reasoning / no word count" line as a belt-and-braces measure.
# Since a fully reliable prompt-side fix can't be guaranteed against a
# reasoning model doing this, the contract is enforced fail-closed here: a
# candidate that reads like leaked reasoning is never stored, full stop.

#: Case-insensitive substrings that only ever appear in a candidate when the
#: model is talking ABOUT the instructions rather than answering them —
#: lifted verbatim from ``_INSTRUCTION_BLOCK``'s own wording (a leak that
#: echoes the contract back at us trips on the contract's own words).
_INSTRUCTION_ECHO_SUBSTRINGS: tuple[str, ...] = ("something like:",)


#: Contract phrases that are also ordinary prose ("at most 3 layers", "a
#: self-contained device"), so they only count next to the contract's own
#: nouns. The 2026-10-11 prod dry run of scripts/gist-cleanup showed the bare
#: substrings flagging thousands of clean scientific gists.
_INSTRUCTION_ECHO_RE = re.compile(
    r"at most \d+ words|self-contained (?:gist|clause|summary)|"
    # "miscount words" is content; the leak is the instruction itself.
    r"\bcount (?:the )?words\b|that's (?:about |around |roughly )?\d+ words|"
    # "words: 11" is a tally; "keywords:", "key words:" and "brainish
    # words: <p, t>" are content, so a number must follow.
    r"(?<!key)(?<!key )\bwords:\s*\d",
    re.IGNORECASE,
)


#: More prompt fragments (output contract): the 'Keep BRIEF <= N words' style budget
#: reminder and the output labels, which :func:`parse_summary` strips from a
#: well-formed answer — so a surviving one is an echo of the prompt.
_PROMPT_FRAGMENT_SUBSTRINGS: tuple[str, ...] = ("keep brief",)


#: Budget reminders and surviving output labels. "≤"/"<=" alone is ordinary
#: maths ("x ≤ 5 nm"), so only a budget phrase counts; labels only at a line
#: start, where :func:`parse_summary` would have stripped a real one.
_PROMPT_FRAGMENT_RE = re.compile(
    r"(?:≤|<=)\s*\d+\s*words|^\s*(?:brief|detail)\s*:",
    re.IGNORECASE | re.MULTILINE,
)


#: Reasoning / chatty openers. A gist is telegraphic ("drop leading articles
#: and pronouns"), so it never starts like this. Anchored at the start of any
#: line of the candidate (reasoning often follows a clean-looking first line).
_REASONING_PREAMBLE_RE = re.compile(
    r"^\s*(?:"
    r"let me|let's|let us|i'll|i will|i need|i should|i can|i'm going|i think|"
    r"okay[,.! ]|ok[,.!]|sure[,.!]|alright[,.!]|hmm\b|wait[,.!]|"
    r"here is|here's|here are|the user|we need|we should|we have|"
    r"looking at"
    r")",
    re.IGNORECASE | re.MULTILINE,
)


#: "First," opens reasoning only as the whole candidate's opener; on a DETAIL
#: line it is an enumeration ("first, X; second, Y") — 2026-10-11 dry run.
_REASONING_OPENER_RE = re.compile(r"\A\s*(?:first[,:]|firstly)", re.IGNORECASE)


#: Contract meta-talk observed in the 2026-10-13 prod audit: the model
#: narrates the BRIEF/DETAIL contract instead of answering it — "adds
#: specifics not in BRIEF: …", "Check BRIEF word count:", "Make sure
#: DETAIL doesn't repeat BRIEF", "(BRIEF: (tabular data) DETAIL:)". A bare
#: all-caps token stays legal (acronym lists: "2D, ARI, AUC, BRIEF,
#: CASIA"), so it only trips in a meta position: followed by a
#: colon/dash, or by a contract verb. Case-sensitive — a lowercased
#: "in brief:" or "the detail must" is ordinary prose.
_CONTRACT_META_CAPS_RE = re.compile(
    r"\b(?:BRIEF|DETAIL)\s*(?::|—|--)"
    r"|\b(?:BRIEF|DETAIL)\s+(?:must|should|cannot|can't|won't|doesn't|"
    r"does not|do not|mentions?|adds?|repeats?|gives|states?|needs?|has|"
    r"is|means|lists?|reads|word count|not)"
)


#: Case-insensitive contract talk: the DETAIL instruction paraphrased back
#: as content ("specifics not in BRIEF", "~1.6k stored gists 2026-10-13")
#: and its verbatim noun list echoed ("quantities, named entities,
#: method, caveats"). Neither phrasing is plausible gloss prose.
_CONTRACT_META_CI_RE = re.compile(
    r"\bspecifics?\s+not\s+in\s+(?:the\s+)?brief\b"
    r"|\bquantities,\s*named\s+entities,\s*method,\s*caveats\b",
    re.IGNORECASE,
)


#: Mid-sentence scratchpad. ``_REASONING_PREAMBLE_RE`` is line-anchored;
#: the same leaks also surface *inside* a gist after sentence-final
#: punctuation or an em-dash: "… repeats. Let me draft:", "… frontier.
#: Wait, DETAIL must…", "… BRIEF. Check: BRIEF ≤ 15". Case-sensitive on
#: purpose — the capital after a sentence break is the tic ("surfaces
#: wait," is a verb, "Let's Talk GenAI" is a course name inside a quote).
_MID_SENTENCE_SCRATCHPAD_RE = re.compile(
    r"(?:[.!?…]['\"’)\]]?\s+|—\s+)"
    r"(?:Let me\b|Let us\b|Wait[,.!—]|Okay[,.!]|Hmm[,.]|Check:|So:)"
)


#: A numbered list is reasoning, not a gist: two or more "1." / "2)" lines.
_NUMBERED_LINE_RE = re.compile(r"^\s*\d+[.)]\s+\S", re.MULTILINE)


#: Hard ceiling on the whole stored summary (BRIEF + DETAIL). The prompt asks
#: for ~15 words + 1-3 terse fragments; this is generous headroom, and past it
#: the text is reasoning run-on, not a gloss.
_SUMMARY_MAX_CHARS = 800


#: A leaked self-verification tally: "boxel(1) platform(2) ... 11 words.".
#: Lowercase word + 1-2 digit count, counting up by one three or more times:
#: one match alone is chemistry or citation notation ("RuO2(110)", "Co(101)",
#: "10(1):19") — 39,762 clean prod gists tripped the old single-match rule —
#: and a non-consecutive run is maths ("sqrt(2), sqrt(3), sqrt(5)").
_TALLY_RE = re.compile(r"\b[a-z][a-z-]*\((\d{1,2})\)")


_TALLY_MIN_MATCHES = 3


def _has_tally(candidate: str) -> bool:
    """Do three word(N) counts run consecutively upward (N, N+1, N+2)?"""
    run, prev = 0, None
    for m in _TALLY_RE.finditer(candidate):
        n = int(m.group(1))
        run = run + 1 if prev is not None and n == prev + 1 else 1
        if run >= _TALLY_MIN_MATCHES:
            return True
        prev = n
    return False


#: A candidate whose BRIEF clause is more than this many times the prompt's
#: own word budget is not a compression failure, it's a different kind of
#: text entirely (usually leaked reasoning running on past the actual gist).
_BRIEF_WORD_OVERSHOOT = 2


#: Sentence-final punctuation. A gist that stops on none of these, and is a
#: verbatim prefix of its own chunk, was cut rather than written.
_SENTENCE_END: tuple[str, ...] = (".", "!", "?", "…", '."', ".'", '?"', '!"')


#: Below this a "prefix" is not evidence of anything — a short chunk's
#: heading, or a gist that legitimately opens with the chunk's own words.
_TRUNCATED_COPY_MIN_CHARS = 20


def _is_truncated_copy(candidate: str, chunk_text: str) -> bool:
    """Is the gist a verbatim prefix of its chunk, stopped mid-sentence?

    Measured on prod 2026-09-18: 1,057 of 121,814 summaries written in a
    week were a verbatim prefix of their own chunk text, all recorded
    ``status='ok'`` — nothing retried them and nothing counted them. The
    reader gets "That said, the new theoretical work that came in overnight
    is directly on point for" and no more.

    A prefix ending on sentence punctuation is *not* this: promoting a short
    chunk's first sentence is a legitimate gist, and what
    :func:`parse_summary` does by design. Only the cut-off case is a failure.
    """
    brief = (candidate or "").split("\n\n", 1)[0].strip()
    source = (chunk_text or "").strip()
    if len(brief) < _TRUNCATED_COPY_MIN_CHARS or not source.startswith(brief):
        return False
    return not brief.endswith(_SENTENCE_END)


#: Paper identifiers a gist may carry only when verifiable (gist guard
#: 2026-10-13): an arXiv id (new ``YYMM.NNNNN`` or legacy
#: ``hep-th/9901001`` shape), a DOI, or a PubMed id. Anything matching
#: these shapes must appear verbatim in the chunk text or in
#: ``ref_identifiers`` of a ref the chunk cites — the prod audit found
#: ~530 stored gists naming ids the source never carried
#: ("doi:10.1126/science.abd1234").
_ARXIV_ID_RE = re.compile(
    r"\barxiv:?\s*(\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z]{2})?/\d{7})(?:v\d+)?",
    re.IGNORECASE,
)


# Parens match only as a balanced, non-empty ``(…)`` group — the same
# bound pdf_sidecar's ``_DOI_SUFFIX`` takes (output contract): a DOI suffix
# legitimately carries ``10.53469/jrse.2026.08(03).19``, but the audit
# runs on model prose where an *unmatched* closer is typesetting
# (``(10.1234/abc)—a result``). Admitting ``)`` wholesale glued that
# closer plus the trailing ``—a`` into the id, which :func:`_norm_id`'s
# *trailing*-closer strip cannot repair — the chunk text and cited_ids
# hold ``10.1234/abc``, so a real, verifiable DOI was refused.
_DOI_ID_RE = re.compile(
    r"\b(10\.\d{4,9}/(?:[^\s\"'()\[\]<>…]|\([^\s\"'()\[\]<>…]+\))+)"
)


_PUBMED_ID_RE = re.compile(r"\b(?:pmid|pubmed)\s*[:#]?\s*(\d{6,9})\b", re.IGNORECASE)


def _norm_id(kind: str, value: str) -> str:
    """Normalize a ``(kind, value)`` pair to the ``kind:value`` form held in
    ``cited_ids``: lowercased (``ref_identifiers`` stores DOIs lowercase),
    arXiv version suffix dropped so ``2301.12345`` and ``2301.12345v2``
    count as the same paper."""
    v = value.strip().lower()
    # DOIs keep a balanced terminal ``)`` (``…08(03)``, output contract).
    v = clean_doi(v.rstrip("…")) if kind == "doi" else v.rstrip(".,;:)]…")
    if kind == "arxiv":
        v = re.sub(r"v\d+$", "", v)
    return f"{kind}:{v}"


def _identifier_reason(
    candidate: str, chunk_text: str, cited_ids: frozenset[str]
) -> str | None:
    """First paper identifier in ``candidate`` verifiable nowhere — it must
    appear verbatim in ``chunk_text`` or in ``cited_ids`` (the
    ``kind:value`` set from :func:`fetch_cited_identifiers`: the chunk's
    own ref plus refs linked from the chunk or its ref).

    A gist that names an identifier its source never carried is the model
    recalling an id from parameters — sometimes even a real one, but not
    checkable against this chunk, so it is refused either way.
    """
    hay = (chunk_text or "").lower()
    for kind, raw in (
        [("arxiv", m.group(1)) for m in _ARXIV_ID_RE.finditer(candidate)]
        + [("doi", m.group(1)) for m in _DOI_ID_RE.finditer(candidate)]
        + [("pubmed", m.group(1)) for m in _PUBMED_ID_RE.finditer(candidate)]
    ):
        norm = _norm_id(kind, raw)
        value = norm.split(":", 1)[1]
        if value in hay or norm in cited_ids:
            continue
        return f"identifier {kind}:{value!r} not in chunk text or cited refs"
    return None


def _reject_reason(
    candidate: str,
    chunk_text: str = "",
    cited_ids: frozenset[str] = frozenset(),
) -> str | None:
    """Cheap, deterministic check for leaked reasoning in a candidate summary.

    Runs on :func:`parse_summary`'s output — already normalized to
    ``"brief\\n\\ndetail"``, or an unlabeled blob when the model dropped the
    BRIEF:/DETAIL: labels entirely (exactly the shape output contract's leak took:
    reasoning prose with no labels, which ``parse_summary`` keeps verbatim
    rather than discarding). Returns the trip reason, or ``None`` when the
    candidate is clean. Deliberately no LLM judge — string/regex checks only,
    so the check itself can never hallucinate or cost a call.

    ``chunk_text``, when given, additionally rejects a gist that is a
    verbatim prefix of its own chunk cut mid-sentence
    (:func:`_is_truncated_copy`) — a copy, not a summary. Together with
    ``cited_ids`` it also grounds the identifier check
    (:func:`_identifier_reason`): an arXiv id / DOI / PMID the chunk text
    never carried and no cited ref resolves is refused by name.
    """
    if not candidate:
        return None
    low = candidate.lower()
    for needle in _INSTRUCTION_ECHO_SUBSTRINGS:
        if needle in low:
            return f"instruction-echo substring {needle!r}"
    if m := _INSTRUCTION_ECHO_RE.search(candidate):
        return f"instruction-echo substring {m.group(0).lower()!r}"
    if _has_tally(candidate):
        return "digit-parenthesis tally pattern"
    for needle in _PROMPT_FRAGMENT_SUBSTRINGS:
        if needle in low:
            return f"prompt-fragment echo {needle!r}"
    if m := _PROMPT_FRAGMENT_RE.search(candidate):
        return f"prompt-fragment echo {m.group(0).strip().lower()!r}"
    if m := _CONTRACT_META_CAPS_RE.search(candidate):
        return f"contract meta-talk {m.group(0).strip()!r}"
    if m := _CONTRACT_META_CI_RE.search(candidate):
        return f"contract meta-talk {m.group(0).strip()!r}"
    if m := _MID_SENTENCE_SCRATCHPAD_RE.search(candidate):
        return f"mid-sentence scratchpad {m.group(0).strip()!r}"
    if _REASONING_PREAMBLE_RE.search(candidate) or _REASONING_OPENER_RE.search(
        candidate
    ):
        return "reasoning preamble"
    if len(_NUMBERED_LINE_RE.findall(candidate)) >= 2:
        return "numbered reasoning list"
    if len(candidate) > _SUMMARY_MAX_CHARS:
        return f"summary over {_SUMMARY_MAX_CHARS} chars ({len(candidate)})"
    brief = candidate.split("\n\n", 1)[0].strip()
    if len(brief) >= 2 and (
        (brief[0] == '"' and brief[-1] == '"')
        or (brief[0] == "'" and brief[-1] == "'")
        or (brief[0] in "“‘" and brief[-1] in "”’")
    ):
        return "quote-wrapped gist"
    brief_words = brief.split()
    if len(brief_words) > _BRIEF_MAX_WORDS * _BRIEF_WORD_OVERSHOOT:
        return f"brief grossly over budget ({len(brief_words)} words)"
    if chunk_text and _is_truncated_copy(candidate, chunk_text):
        return "verbatim prefix of the chunk, cut mid-sentence"
    return _identifier_reason(candidate, chunk_text, cited_ids)


#: Repair attempts after the first contract-violating candidate
#: (gist guard 2026-10-13). The specific trip reason is fed back verbatim
#: so the model can fix *that* problem — an invented identifier, a leaked
#: "Let me draft:" — rather than getting a generic scolding. After this
#: many repairs the chunk keeps its old gist (or none) and the refusal is
#: recorded on the lease (``_mark_failed``), where the retry cap and the
#: ``scripts/gist-cleanup`` repair sweep find it.
GIST_REPAIR_ATTEMPTS = 2


#: The length-overrun rejection :func:`_reject_reason` returns
#: (``f"brief grossly over budget ({n} words)"``). It means the rung
#: cannot compress to the gist budget — a capability miss, not a
#: wording slip — so re-prompting the same model re-bills the same
#: failure. With a bigger rung wired the first such verdict skips the
#: repair turns and escalates straight away (output contract), and
#: :class:`_RungHealth` counts it toward the per-model cooldown.
_BRIEF_OVERRUN_PREFIX = "brief grossly over budget"


class GistRejectedError(ValueError):
    """Every repair attempt still failed the output contract.

    The write is refused (the chunk keeps its old gist, or none); the
    reason rides along in the message so ``_mark_failed``'s ``last_error``
    names what to fix on the next pass.
    """


def _repair_message(reason: str) -> dict[str, str]:
    """The user turn appended after a rejected candidate — the *specific*
    contract reason plus the two-line reminder."""
    return {
        "role": "user",
        "content": (
            f"That reply was rejected: {reason}. Output ONLY the two "
            "required lines, BRIEF: and DETAIL: — no reasoning, no "
            "commentary, no word tallies, and only identifiers that appear "
            "verbatim in the passage."
        ),
    }


def _is_numeric_dump(text: str) -> bool:
    """True if the chunk is mostly digits — a data table or coordinate dump.

    The claim filters cheaply (length/kind) in SQL; this catches the
    numeric/coordinate dumps that aren't worth an LLM call (they only invite
    hallucinated meaning). Cheap pure-Python char count, run on the ≤batch_size
    claimed rows — not on the whole table.
    """
    if not text:
        return False
    return sum(c.isdigit() for c in text) / len(text) > MAX_DIGIT_FRACTION


def _contract_gate(claim: _Claimed) -> Callable[[Any], bool | str]:
    """The output contract as the router's hard gate (an ``AcceptFn``).

    Threaded into ``LlmRequest.accept`` when the client is a
    :class:`DispatchClient`: a candidate that trips :func:`_reject_reason`
    is a *recorded* gate rejection — the attempt's route-log row carries
    ``features.gate_verdict='rejected'`` plus the trip reason — instead of
    an invisible caller-side retry (output contract). An empty/unparseable reply
    rejects as ``"empty summary"``, the same verdict :func:`parse_summary`
    applies.
    """

    def _gate(result: Any) -> bool | str:
        try:
            candidate = parse_summary(result.text)
        except EmptySummaryError:
            return "empty summary"
        return _reject_reason(candidate, claim.text, cited_ids=claim.cited_ids) or True

    return _gate
