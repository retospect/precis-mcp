"""Shared keyword cleaning and cosine ranking, independent of persistence."""

import re
from collections.abc import Callable, Iterable
from typing import Any

import numpy as np

from precis.embedder import Embedder
from precis.utils.mentions import strip_page_anchor_links
from precis.utils.rake import extract_keywords as _rake_phrases

_TOP_K = 8
_RAKE_POOL = 40

#: JATS/HTML tags — ``<br/>``, ``<sub>``, ``<p class="block-type">`` —
#: whose names and attribute words otherwise tokenise as keywords
#: ('br', 'sub', 'p block-type text'). Requiring a letter right after
#: ``<`` keeps ``x < y`` prose untouched; ``[^<>\n]`` keeps a stray
#: ``<`` from eating across lines.
_TAG_RE = re.compile(r"</?[A-Za-z][^<>\n]*>")

#: Markdown image markers (``![](_page_19_Figure_1.jpeg)``): the asset
#: path's tokens ('page', 'figure', 'jpeg') are pure residue — the
#: display path scrubs the same shape for agents
#: (``handlers._paper_text``); same rule, keyword side.
_IMAGE_MARKER_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")

#: Character entities — ``&nbsp;`` ``&amp;`` ``&#x27;`` — that survived
#: ingest. Whitespace or punctuation semantically; their names
#: ('nbsp', 'amp') would otherwise read as keyword tokens.
_ENTITY_RE = re.compile(r"&(?:[A-Za-z][A-Za-z0-9]*|#\d+|#x[0-9A-Fa-f]+);")

#: Absolute URLs and bare ``www.`` hosts — the path fragments tokenise
#: into 'doi'/'org'/'10'-style slugs. Runs after the tag strip so a
#: URL inside an attribute (``<a href="…">``) is already gone and
#: ``\S+`` never has to survive tag syntax.
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)


def _is_table_line(line: str) -> bool:
    """True when a line is a table grid row, not prose.

    Opens with ``|`` (Marker's markdown-grid shape, including the
    ``|---|---|`` separator) or carries ≥2 pipes — three unanchored
    cells, the JATS/acatome dump shape ('model | r | ρ'). Single-pipe
    prose (``a | b``) survives; the rare inline pipe pair
    (``{x | p | q}``) is the accepted collateral — much rarer in this
    corpus than unmarked grid rows.
    """
    return line.lstrip().startswith("|") or line.count("|") >= 2


def _clean_residue(text: str) -> str:
    """Inline residue strip, line-structure preserving.

    Shared by :func:`_clean_keyword_text` (which then drops table
    lines) and the search row's table-caption cells
    (``handlers._paper_text._chunk_keywords_or_caption``) — a header
    cell like ``vinyl<br/>alcohol`` renders 'vinyl alcohol' rather
    than echoing literal markup. Order matters: image markers and
    page-anchor links first (their ``(…)`` targets would confuse the
    later passes), then tags, entities, URLs — a URL inside a tag
    attribute (``<a href="…">``) is already gone by then, so ``\\S+``
    never meets tag syntax. Page-anchor links (``[11](#page-5-0)``)
    fold back to ``[11]``: the citation mark is real text, only the
    dead anchor is residue.
    """
    text = _IMAGE_MARKER_RE.sub(" ", text)
    text = strip_page_anchor_links(text)
    text = _TAG_RE.sub(" ", text)
    text = _ENTITY_RE.sub(" ", text)
    return _URL_RE.sub(" ", text)


def _clean_keyword_text(text: str) -> str:
    """Strip markup + table-dump residue before RAKE candidate generation.

    :func:`_clean_residue` does the inline strip; the table-line drop
    runs last so a markdown grid's cell words can't fuse into one
    phrase.
    """
    return "\n".join(
        ln for ln in _clean_residue(text).splitlines() if not _is_table_line(ln)
    )


#: ``et al`` anywhere — pure citation residue ('rahman et al',
#: '00151-4 tao et al'). A lone surname that survives as its own
#: candidate is tolerated; the rule kills the telltale pair.
_ET_AL_RE = re.compile(r"\bet al\b")

#: Manuscript/DOI ids and year-letter tails (``00151-4``, ``2024a``),
#: full-matched per token. Anchored on 4+ leading digits so real
#: numeric compounds ('235u', '4h-sic', '365nm', 'mof-5') stay.
_CITATION_ID_RE = re.compile(r"\d{4,}[a-z]?(?:-\d+)?")

#: Run-in section headings that fuse with the phrase following them —
#: a JATS ``Keywords:``/``Article info`` heading ahead of a topic word
#: produces 'keywords polyethylene'. The plural forms only: 'keyword
#: extraction' singular is a real topic.
_LEADING_HEADING_RE = re.compile(
    r"^(?:keywords|key words|index terms|subject terms|mesh terms|"
    r"article info|article information)\b"
)

#: URL/DOI slugs as whole words inside a candidate.
_URL_TOKENS: frozenset[str] = frozenset({"http", "https", "www", "doi", "dx"})

#: Marker/acatome class names that survive when markup lost only its
#: brackets ('li li block-type listitem' already bare).
_MARKUP_TOKENS: frozenset[str] = frozenset({"block-type", "listitem"})

#: ISO-4/LTWA journal-name fragments ('sci', 'technol', 'lett',
#: 'mater', …). One alone can be a coincidental word — 'water res'
#: keeps; TWO inside a ≤4-word candidate is a journal-name tail
#: ('carbon capture sci technol', 'j am chem soc', 'phys rev lett'),
#: and a bare single fragment is never a topic ('technol' alone).
#: Deliberately fragments only: complete words ('nature', 'science',
#: 'energy', 'letters', 'polymer', 'cell', 'colloid', 'langmuir')
#: stay out — they carry topic, and 'nano lett' surviving beats
#: losing 'langmuir' to a name that is also a phenomenon.
_JOURNAL_ABBREV_TOKENS: frozenset[str] = frozenset(
    {
        "j",
        "sci",
        "technol",
        "lett",
        "phys",
        "chem",
        "mater",
        "appl",
        "adv",
        "res",
        "int",
        "rev",
        "proc",
        "nat",
        "natl",
        "acad",
        "soc",
        "eng",
        "med",
        "biol",
        "comput",
        "theor",
        "environ",
        "sustain",
        "catal",
        "polym",
        "cryst",
        "commun",
        "anal",
        "chim",
        "acta",
        "inorg",
        "org",
        "mol",
        "nanotechnol",
        "nanosci",
        "exp",
        "clin",
        "immunol",
        "pharmacol",
        "toxicol",
        "virol",
        "microbiol",
        "genet",
        "neurosci",
        "neurol",
        "psychol",
        "geol",
        "astrophys",
        "astron",
        "mech",
        "annu",
        "curr",
        "opin",
        "funct",
        "electrochem",
        "electrochim",
        "photochem",
        "photobiol",
        "biochem",
        "biophys",
        "bioorg",
        "medchem",
        "bioinform",
        "bioresour",
        "biotechnol",
        "eur",
        "angew",
        "acs",
        "rsc",
        "acc",
        "ceram",
        "des",
        "discov",
        "prod",
        "spectrom",
        "ed",
        "mod",
        "opt",
        "bull",
        "rep",
        "ind",
        "express",
        "surf",
        "hydrog",
        "ecol",
        "nucl",
        "radiat",
        "instrum",
        "meas",
        "metall",
        "compd",
        "magn",
        "supercond",
        "semicond",
        "thermochim",
        "calorim",
        "chromatogr",
        "microsc",
        "crystallogr",
        "synchrotron",
        "abstr",
        "ext",
        "conf",
        "symp",
    }
)

#: Whole-candidate match — section headings and publisher chrome that
#: read as topics to RAKE but carry nothing ('article info',
#: 'keywords', 'supporting information'). Exact match only, so a real
#: phrase keeps the word inside it ('periodic table', 'figure of
#: merit' survive while bare 'figure' drops).
_BOILERPLATE_PHRASES: frozenset[str] = frozenset(
    {
        "abstract",
        "keywords",
        "key words",
        "index terms",
        "subject terms",
        "mesh terms",
        "article",
        "article info",
        "article information",
        "article history",
        "article metrics",
        "journal",
        "editorial",
        "author information",
        "author info",
        "corresponding author",
        "corresponding authors",
        "equal contribution",
        "contributed equally",
        "these authors contributed equally",
        "author contributions",
        "credit author statement",
        "authorship contribution statement",
        "supporting information",
        "supplementary information",
        "additional information",
        "associated content",
        "related content",
        "recommended articles",
        "data availability",
        "data availability statement",
        "declaration of interest",
        "declaration of competing interest",
        "conflict of interest",
        "conflicts of interest",
        "acknowledgement",
        "acknowledgements",
        "acknowledgment",
        "acknowledgments",
        "graphical abstract",
        "highlights",
        "table of contents",
        "references",
        "notes",
        "appendix",
        "figure",
        "fig",
        "table",
        "scheme",
        "equation",
        "section",
        "chapter",
        "page",
        "vol",
        "pp",
        "edn",
        "issn",
        "isbn",
        "open access",
        "all rights reserved",
        "creative commons",
        "copyright",
        "publisher",
        "preprint",
        "arxiv",
        "download pdf",
        "view pdf",
        "full text",
        "crossmark",
        "check for updates",
        "rights and permissions",
        "get rights and content",
        "peer review",
        "peer reviewed",
        "available online",
        "published online",
        "received",
        "accepted",
        "revised",
        "early view",
    }
)


def _is_junk_keyword(candidate: str) -> bool:
    """True when a RAKE candidate is residue, not a topic.

    Candidates arrive as RAKE emits them — lowercase, space-joined
    words. The rules cover the audit's residue classes that text
    cleaning can't reach: citation residue ('rahman et al',
    ``00151-4`` ids), journal-abbreviation tails ('carbon capture
    sci technol'), boilerplate headings ('article info'), URL slugs,
    Marker class names ('block-type'), LaTeX underscores ('z_
    gamma') and bare single letters, which are never a topic.
    """
    cand = candidate.strip().lower()
    if len(cand) <= 1 or "_" in cand or cand in _BOILERPLATE_PHRASES:
        return True
    if _ET_AL_RE.search(cand) or _LEADING_HEADING_RE.match(cand):
        return True
    tokens = cand.split()
    if any(t in _URL_TOKENS or t in _MARKUP_TOKENS for t in tokens):
        return True
    if any(_CITATION_ID_RE.fullmatch(t) for t in tokens):
        return True
    journal = sum(t in _JOURNAL_ABBREV_TOKENS for t in tokens)
    # Two fragments anywhere convict ('carbon capture sci technol',
    # 'j am chem soc'); a bare fragment alone is never a topic. A
    # fragment TAIL after ≥2 real words is the same journal name cut
    # by its own abbreviation periods ('carbon capture sci.') — one
    # real word keeps ('water res', 'green chem', 'nano lett').
    if journal >= 2 or (len(tokens) == 1 and journal == 1):
        return True
    return tokens[-1] in _JOURNAL_ABBREV_TOKENS and len(tokens) - journal >= 2


def _top_k_keywords(
    ranked: Iterable[tuple[float | None, str, str | None]],
) -> list[dict[str, Any]]:
    """Top-K of an already ranked ``(score, long, short)`` stream.

    Dedupe by abbrev pair: if the stream contains both the short
    ("MOF") and the long ("metal-organic framework") of the same
    abbrev, keep just one entry (the higher-ranked). Walk top-down,
    track seen abbrev-keys.
    """
    seen_keys: set[str] = set()
    kept: list[dict[str, Any]] = []
    for score, long_form, cand_short in ranked:
        key = (cand_short or long_form).lower()
        if key in seen_keys:
            continue
        seen_keys.add(key)
        kept.append({"short": cand_short, "long": long_form, "score": score})
        if len(kept) >= _TOP_K:
            break
    return kept


def _score_keyword_candidates(
    chunk_embedding: list[float],
    candidate_meta: list[tuple[str, str | None]],
    cand_vecs: list[list[float]],
) -> list[dict[str, Any]]:
    """Score one chunk's slice without changing candidate order or dedup.

    The cosine ranking runs as numpy matrix ops (one ``mat @ chunk``
    dot-product row + one norm row for the whole candidate matrix)
    instead of a pure-Python per-candidate loop — identical scores to
    within float64 accumulation-order tolerance, and the descending
    sort is Python-side and stable, so equal scores keep their
    original candidate order exactly as before (the METHOD is
    unchanged: same candidates, same cosine, same top-K).
    """
    if not cand_vecs:
        return []
    # A ragged or wrong-dim candidate vector raises here (np.asarray
    # / matmul) — same per-chunk failure boundary the old strict zip
    # enforced.
    chunk = np.asarray(chunk_embedding, dtype=np.float64)
    mat = np.asarray(cand_vecs, dtype=np.float64)
    denom = float(np.linalg.norm(chunk)) * np.linalg.norm(mat, axis=1)
    dots = mat @ chunk
    scores = np.divide(dots, denom, out=np.zeros(dots.shape), where=denom != 0.0)
    scored: list[tuple[float, str, str | None]] = [
        (float(s), long_form, cand_short)
        for s, (long_form, cand_short) in zip(scores, candidate_meta, strict=True)
    ]

    scored.sort(key=lambda t: t[0], reverse=True)
    return _top_k_keywords(scored)


def extract_chunk_keywords(
    *,
    chunk_text: str,
    chunk_embedding: list[float],
    abbrevs: dict[str, str],
    embedder: Embedder,
    rake: Callable[..., list[str]] = _rake_phrases,
) -> list[dict[str, Any]]:
    """Return the top-K KeyBERT keywords for one chunk.

    Pure compute (modulo embedder calls). Returns the rich form
    ``[{"short": str|None, "long": str, "score": float}, ...]``,
    descending by score.

    Algorithm:
      1. RAKE candidate generation (up to ``_RAKE_POOL`` phrases) on
         cleaned text — :func:`_clean_keyword_text` strips markup and
         table-dump residue, :func:`_is_junk_keyword` drops
         citation/boilerplate candidates.
      2. For each candidate: if it matches a known short, embed its
         long form (richer context for bge-m3). Otherwise embed as-is.
      3. Cosine vs. chunk embedding; descending sort.
      4. Take top-K; merge abbrev pairs (``MOF`` + ``metal-organic
         framework`` collapse to one entry).
    """
    candidate_meta = _prepare_keyword_candidates(chunk_text, abbrevs, rake=rake)
    if not candidate_meta:
        return []
    cand_vecs = embedder.embed([long_form for long_form, _ in candidate_meta])
    return _score_keyword_candidates(chunk_embedding, candidate_meta, cand_vecs)


def extract_statistical_keywords(
    *,
    chunk_text: str,
    abbrevs: dict[str, str],
    rake: Callable[..., list[str]] = _rake_phrases,
) -> list[dict[str, Any]]:
    """Return the tier-1 keywords for one chunk: the same cleaned,
    junk-filtered RAKE candidates KeyBERT ranks, kept in RAKE's own
    order (degree/frequency phrase score) — no embedder, no vector
    Same ``[{"short", "long", "score"}, ...]`` shape and
    abbrev-pair dedupe as :func:`extract_chunk_keywords`; ``score`` is
    ``None`` because no cosine was computed."""
    return _top_k_keywords(
        (None, long_form, cand_short)
        for long_form, cand_short in _prepare_keyword_candidates(
            chunk_text, abbrevs, rake=rake
        )
    )


def _prepare_keyword_candidates(
    chunk_text: str,
    abbrevs: dict[str, str],
    *,
    rake: Callable[..., list[str]] = _rake_phrases,
) -> list[tuple[str, str | None]]:
    """Keep each candidate's embedding text and paper-local short form."""
    candidates = [
        cand
        for cand in rake(_clean_keyword_text(chunk_text), max_keywords=_RAKE_POOL)
        if not _is_junk_keyword(cand)
    ]

    # Build the candidate→embedding_text mapping (long-form if known
    # short). We preserve the candidate-as-it-appeared for short-
    # form annotation downstream.
    short_to_long: dict[str, str] = {}
    long_to_short: dict[str, str] = {}
    for short, long_form in abbrevs.items():
        short_to_long[short.lower()] = long_form
        long_to_short[long_form.lower()] = short

    candidate_meta: list[tuple[str, str | None]] = []  # (long-form, short or None)
    for cand in candidates:
        cand_l = cand.lower()
        long_form = short_to_long.get(cand_l, cand)
        # If candidate is the long form of a known abbrev, attach the
        # short. If candidate IS a short, long is short_to_long[c].
        cand_short: str | None
        if cand_l in short_to_long:
            cand_short = next(s for s in abbrevs if s.lower() == cand_l)
        elif cand_l in long_to_short:
            cand_short = long_to_short[cand_l]
        else:
            cand_short = None
        candidate_meta.append((long_form, cand_short))
    return candidate_meta
