"""Narration layer — turn any draft into a *voice score*.

Cross-cutting, NOT a doc type: every draft (patent / techreport / paper / …)
narrates through this one layer, just as they all export to docx/pdf. The
layer reads three things off a draft and never writes back:

- **who says it** — per-chunk ``meta.voice`` / ``meta.lang`` (falling back to a
  draft- or call-level default). Chunks already carry a ``meta`` dict, so this
  is metadata, no new kind and no migration.
- **the words** — the chunk prose, made *speakable*: inline handles
  (``[pc12]`` / ``[[dc4]]``), math, code fences and markdown emphasis are
  stripped/spoken so the ear gets clean text, never raw markup. Chemistry
  notation pulled verbatim from a title/abstract is deterministically
  respoken (:func:`precis.draft.chem_speak.speak_chemistry` — ``Zn(NO3)2·6H2O``
  → "zinc nitrate hexahydrate", ``MOF-74`` → "MOF 74") *after* the lexicon so
  a user override of a specific formula's surface form wins. The formula
  table lives in the ``chemistry`` section of ``data/tts_lexicon.json``.
  Curated CAS numbers and IUPAC names also expand. Matching unambiguous
  chem-cache records can supply PubChem synonyms with a local store read.
  Once
  :func:`split_by_script` has settled a span's language, its numerals are
  spelled out deterministically (:func:`precis.draft.verbalize.verbalize_text`:
  abbreviations per ``data/tts_lexicon.json``, relative dates anchored to
  ``episode_date`` when given, then numbers) so the draft can keep "1,000" on the page while the synth hears "one
  thousand" — Kokoro/espeak mispronounces raw digit strings otherwise; this
  also spells out the bare designator number ``chem_speak`` leaves behind
  (``MOF 74`` → "Mof seventy-four").
- **how special words sound** — an optional pronunciation **lexicon**
  (``surface → respelling``), the abbrev-class feature: keep the prose clean
  and fix "precis", arXiv, names, jargon out-of-band.

Output is a list of :class:`NarrationSegment` (text + voice + lang + kind); the
audio renderer (:mod:`precis.export.audio`) drives a TTS synth from it. This
module is pure (store reads only) and TTS-agnostic, so it unit-tests without a
model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from precis.draft.chem_speak import speak_chemistry
from precis.draft.verbalize import verbalize_text
from precis.utils import adsorbate_star

# Chunk kinds skipped for the ear (v1): structural containers, and
# figures/tables/code/glossary that don't read aloud as prose.
_SKIP_KINDS = frozenset({"ulist", "olist", "figure", "table", "code", "term"})

# Where CJK spans route by default when a block mixes scripts (see
# ``split_by_script``). ``ja`` / ``jf_alpha`` is the live need (the Japanese
# reading cast); a Chinese draft overrides via ``meta.cjk_lang='cmn'``.
_DEFAULT_CJK_VOICE = "jf_alpha"
_DEFAULT_CJK_LANG = "ja"

# Inline draft handles / citations: [pc12], [[dc4]], [§a~3] — and, per
# gr372774, any kind's 2-letter-prefix handle riding inline in cast/brief
# prose ([fi<id>] finding, [pc<id>]/[pa<id>] paper cites, adjacent runs like
# [fi1][fi2] included). Every kind prefix in this codebase is exactly 2
# lowercase letters, so this one pattern already covers all of them — no
# per-kind list to keep in sync. Dropped for the ear; the trailing
# whitespace collapse in speakable() below cleans up the space a removed
# handle leaves behind.
_REF = re.compile(r"\[\[[^\]]+\]\]|\[(?:[a-z]{2}\d+[a-z0-9~]*|§[^\]]+)\]")
#: An author-escaped ``\$`` is a literal dollar (the lint's advice for money),
#: never a math delimiter — the draft exporters stash it before math matching,
#: and so does :func:`speakable` (a private-use placeholder, restored last).
_ESCAPED_DOLLAR = re.compile(r"\\\$")
_DOLLAR_PLACEHOLDER = "\ue000"
_DISPLAY_MATH = re.compile(r"\$\$.+?\$\$", re.DOTALL)
_INLINE_MATH = re.compile(r"\$[^$]+\$")
_CODE = re.compile(r"`([^`]+)`")
_BOLD = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
#: Same shape as the export/linkify italic rule — a ``*`` touching an
#: element symbol is adsorbate notation, not emphasis (gr674905).
_ITALIC = re.compile(
    rf"(?<![*\w\\])\*(?!\s){adsorbate_star.STAR_NOT_FOLLOWED_BY_ELEMENT}"
    rf"([^*]+?)(?<![\s\\]){adsorbate_star.STAR_NOT_PRECEDED_BY_ELEMENT}\*(?!\w)"
)
_SUBSUP = re.compile(r"</?su[bp]>")
# Stray backslashes that leak into prose — a LaTeX line-break ``\\``, a
# control-space ``\ ``, an escaped char (``\%`` / ``\_``), or a leaked macro
# (``\gamma``) — are voiced by the TTS as the *word* "backslash". Drop any run
# of them (→ a space, so line-breaks still separate words). Runs after math, so
# real equations aren't touched. Plus bare ``^`` sup/sub carets (``sp^2`` →
# ``sp2``), which otherwise read as "caret".
_BACKSLASH = re.compile(r"\\+")
_CARET = re.compile(r"[\^](?=\w)")
_WS = re.compile(r"\s+")

# Markdown prose (the news-briefing producer path, not draft chunks): a link
# ``[text](url)`` reads as its anchor text; bare URLs and heading/list markers
# are dropped for the ear.
_MD_LINK = re.compile(r"\[([^\]]+)\]\((?:[^)]*)\)")
_BARE_URL = re.compile(r"https?://\S+")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+", re.MULTILINE)
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+", re.MULTILINE)
# A list-item *line* (same marker grammar, anchored per line): a markdown list
# block is split into one segment per item so the stitcher's inter-segment
# silence lands between items. Without this the whole list collapsed into one
# run-on paragraph — wire headlines carry no terminal punctuation, so the voice
# ran "…ahead of the UN General Assembly The US will allow…" straight through.
_LIST_LINE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
# Closing quotes/brackets a sentence may legitimately end on; the character
# before them decides whether the item still needs a terminal period.
_TRAILING_CLOSERS = "'\"”’)]"

# Any Unicode letter or digit (\w minus underscore — covers CJK/kana too via
# Python's re). A block/segment with none of these has nothing for a voice to
# say — punctuation-only markup like a "---" horizontal rule, once stripped,
# phonemizes to zero batches and crashes Kokoro's np.concatenate (the
# cast_audio crash-loop this guards). Used everywhere "empty" was previously
# the only drop condition.
_HAS_VOICE = re.compile(r"[^\W_]")

# ── math → speech (gr690199 C) ───────────────────────────────────────────
#
# ``math_speech`` modes: ``skip`` keeps the original behavior (a display
# equation becomes the "equation" cue, inline math drops), ``brief`` (the
# default) speaks each expression through a compact pure-Python heuristic,
# ``full`` speaks the structure verbosely (parenthesised groups said aloud,
# every caret "to the power of"). The accessibility grade — MathSpeak /
# ClearSpeak via the Speech Rule Engine over MathML — is deferred until a
# math-heavy draft is actually cast; a per-equation author override rides the
# pronunciation-lexicon pattern (``meta.pronunciation`` / the personal
# lexicon): key the entry by the raw TeX, and the override wins over the
# heuristic (see ``_math_override``).
_MATH_SPEECH_MODES = frozenset({"skip", "brief", "full"})


def _math_speech_mode(value: Any) -> str:
    mode = str(value or "brief").strip().lower()
    return mode if mode in _MATH_SPEECH_MODES else "brief"


_GREEK = {
    "alpha": "alpha",
    "beta": "beta",
    "gamma": "gamma",
    "delta": "delta",
    "epsilon": "epsilon",
    "varepsilon": "epsilon",
    "zeta": "zeta",
    "eta": "eta",
    "theta": "theta",
    "vartheta": "theta",
    "iota": "iota",
    "kappa": "kappa",
    "lambda": "lambda",
    "mu": "mu",
    "nu": "nu",
    "xi": "xi",
    "pi": "pi",
    "varpi": "pi",
    "rho": "rho",
    "varrho": "rho",
    "sigma": "sigma",
    "varsigma": "sigma",
    "tau": "tau",
    "upsilon": "upsilon",
    "phi": "phi",
    "varphi": "phi",
    "chi": "chi",
    "psi": "psi",
    "omega": "omega",
    "Gamma": "capital gamma",
    "Delta": "capital delta",
    "Theta": "capital theta",
    "Lambda": "capital lambda",
    "Xi": "capital xi",
    "Pi": "capital pi",
    "Sigma": "capital sigma",
    "Upsilon": "capital upsilon",
    "Phi": "capital phi",
    "Psi": "capital psi",
    "Omega": "capital omega",
}

#: Named LaTeX macros → spoken words. Substituted longest-name-first so
#: ``\supseteq`` beats ``\supset`` beats ``\sup`` and ``\sinh`` beats
#: ``\sin``. Structural commands (``\frac``, ``\sqrt``) are handled before
#: this table ever runs.
_MACRO_WORDS = {
    # functions
    "arccos": "arc cosine",
    "arcsin": "arc sine",
    "arctan": "arc tangent",
    "cosh": "hyperbolic cosine",
    "sinh": "hyperbolic sine",
    "tanh": "hyperbolic tangent",
    "cos": "cosine",
    "csc": "cosecant",
    "cot": "cotangent",
    "sec": "secant",
    "sin": "sine",
    "tan": "tangent",
    "log": "log",
    "ln": "natural log",
    "exp": "exponential",
    "lim": "the limit of",
    "max": "maximum",
    "min": "minimum",
    "sup": "supremum",
    "inf": "infimum",
    "arg": "argument",
    "det": "determinant",
    "dim": "dimension",
    "ker": "kernel",
    "deg": "degree",
    "gcd": "the greatest common divisor",
    "mod": "mod",
    # big operators (the limit-carrying ones — \sum_{a}^{b} — are matched
    # with their limits by _BIGOP_LIM before this table runs)
    "bmod": "mod",
    # relations
    "subseteq": "a subset of or equal to",
    "supseteq": "a superset of or equal to",
    "nsubseteq": "not a subset of",
    "subset": "a subset of",
    "supset": "a superset of",
    "notin": "not in",
    "in": "in",
    "ni": "contains",
    "cup": "union",
    "cap": "intersection",
    "setminus": "minus",
    "emptyset": "the empty set",
    "varnothing": "the empty set",
    "leq": "less than or equal to",
    "le": "less than or equal to",
    "geq": "greater than or equal to",
    "ge": "greater than or equal to",
    "neq": "not equal to",
    "ne": "not equal to",
    "nless": "not less than",
    "ngtr": "not greater than",
    "approx": "approximately equal to",
    "simeq": "approximately equal to",
    "sim": "similar to",
    "cong": "congruent to",
    "equiv": "equivalent to",
    "propto": "proportional to",
    "ll": "much less than",
    "gg": "much greater than",
    "perp": "perpendicular to",
    "parallel": "parallel to",
    "mid": "divides",
    "nmid": "does not divide",
    # arrows & logic
    "longrightarrow": "to",
    "rightarrow": "to",
    "to": "to",
    "leftarrow": "from",
    "mapsto": "maps to",
    "Longrightarrow": "implies",
    "Rightarrow": "implies",
    "implies": "implies",
    "impliedby": "is implied by",
    "Longleftrightarrow": "if and only if",
    "Leftrightarrow": "if and only if",
    "leftrightarrow": "if and only if",
    "iff": "if and only if",
    "Leftarrow": "is implied by",
    "forall": "for all",
    "exists": "there exists",
    "nexists": "there does not exist",
    "lnot": "not",
    "neg": "not",
    "land": "and",
    "lor": "or",
    "wedge": "and",
    "vee": "or",
    # misc
    "partial": "partial",
    "nabla": "nabla",
    "infty": "infinity",
    "pm": "plus or minus",
    "mp": "minus or plus",
    "times": "times",
    "cdot": "times",
    "div": "divided by",
    "circ": "composed with",
    "oplus": "direct sum",
    "otimes": "tensor product",
    "angle": "angle",
    "triangle": "triangle",
    "degree": "degrees",
    "ldots": "and so on",
    "cdots": "and so on",
    "vdots": "and so on",
    "ddots": "and so on",
    "dots": "and so on",
    "prime": "prime",
    "hbar": "h bar",
    "ell": "l",
    "aleph": "aleph",
    "Re": "the real part of",
    "Im": "the imaginary part of",
    "top": "top",
    "bot": "bottom",
    "vdash": "proves",
    "models": "models",
}

#: Bare-symbol → spoken words (unicode operators + ASCII), applied after
#: macro expansion. Multi-char order inside a plain loop doesn't matter —
#: none is a prefix of another except ``=`` vs ``<=`` (rare raw; LaTeX
#: writes ``\leq``).
_MATH_SYMBOL_WORDS = (
    ("±", " plus or minus "),
    ("∓", " minus or plus "),
    ("≤", " less than or equal to "),
    ("≥", " greater than or equal to "),
    ("≠", " not equal to "),
    ("≈", " approximately equal to "),
    ("≡", " equivalent to "),
    ("∝", " proportional to "),
    ("∞", " infinity "),
    ("∂", " partial "),
    ("∇", " nabla "),
    ("∉", " not in "),
    ("∈", " in "),
    ("⊆", " a subset of or equal to "),
    ("⊂", " a subset of "),
    ("⊃", " a superset of "),
    ("∪", " union "),
    ("∩", " intersection "),
    ("∅", " the empty set "),
    ("∀", " for all "),
    ("∃", " there exists "),
    ("⇒", " implies "),
    ("⇔", " if and only if "),
    ("↔", " if and only if "),
    ("↦", " maps to "),
    ("→", " to "),
    ("×", " times "),
    ("÷", " divided by "),
    ("·", " times "),
    ("−", " minus "),
    ("°", " degrees "),
    ("″", " double prime "),
    ("′", " prime "),
    ("…", " and so on "),
    ("√", " the square root of "),
    ("∫", " the integral of "),
    ("∑", " the sum of "),
    ("∏", " the product of "),
    ("⊥", " perpendicular to "),
    ("∥", " parallel to "),
    ("∠", " angle "),
    ("=", " equals "),
    ("<", " less than "),
    (">", " greater than "),
    ("+", " plus "),
    ("-", " minus "),
    ("*", " times "),
    ("/", " over "),
    ("%", " percent "),
    ("'", " prime "),
    ("|", " "),
    ("&", " "),
    ("~", " "),
)

_FRAC = re.compile(r"\\[dt]?frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}")
_BINOM = re.compile(r"\\binom\s*\{([^{}]*)\}\s*\{([^{}]*)\}")
_SQRT_OPT = re.compile(r"\\sqrt\s*\[([^\]]*)\]\s*\{([^{}]*)\}")
_SQRT = re.compile(r"\\sqrt\s*\{([^{}]*)\}")
_SQRT_BARE = re.compile(r"\\sqrt\s*([A-Za-z0-9])")
_ACCENT = re.compile(
    r"\\(vec|overrightarrow|overleftarrow|hat|bar|overline|tilde|dot|ddot"
    r"|widehat|widetilde)\s*\{([^{}]*)\}"
)
_ACCENT_BARE = re.compile(r"\\(vec|hat|bar|tilde|dot|ddot)\s+([A-Za-z0-9])")
_ACCENT_POSTFIX = {
    "hat": "hat",
    "widehat": "hat",
    "bar": "bar",
    "overline": "bar",
    "tilde": "tilde",
    "widetilde": "tilde",
    "dot": "dot",
    "ddot": "double dot",
}
_ACCENT_PREFIX = {
    "vec": "vector",
    "overrightarrow": "vector",
    "overleftarrow": "vector",
}
_UNWRAP = re.compile(
    r"\\(?:text|mathrm|mathbf|mathit|mathsf|mathcal|mathfrak|mathscr|mathbb"
    r"|operatorname|boldsymbol|boxed|underline|mathrm)\s*\{([^{}]*)\}"
)
_GROUPING_CMD = re.compile(
    r"\\(?:biggl|biggr|bigg|Biggl|Biggr|Bigg|bigl|bigr|Bigl|Bigr|big|Big"
    r"|left|right|middle|displaystyle|limits|nolimits|mathstrut|vphantom"
    r"|hphantom|phantom)(?![A-Za-z])"
)
_SPACING_CMD = re.compile(r"\\[,;:!> ]")
_BEGIN_END = re.compile(r"\\(?:begin|end)\s*\{[^}]*\}")
#: ``\sum`` / ``\int`` etc. WITH their ``_``/``^`` limits, matched before the
#: generic macro pass so the bounds land in the right spoken position:
#: ``\sum_{i=1}^{n}`` → "the sum from i equals 1 to n of". The limit arg is a
#: brace group or a bare token (possibly a macro, e.g. ``^\infty`` — the
#: macro pass expands it inside the substituted text).
_BIGOP_WORDS = {
    "sum": "the sum",
    "prod": "the product",
    "bigcup": "the union",
    "bigcap": "the intersection",
    "bigoplus": "the direct sum",
    "bigotimes": "the tensor product",
    "int": "the integral",
    "iint": "the double integral",
    "iiint": "the triple integral",
    "oint": "the contour integral",
}
_BIGOP_LIM = re.compile(
    r"\\(iiint|iint|oint|int|bigoplus|bigotimes|bigcup|bigcap|sum|prod)"
    r"(?![A-Za-z])"
    r"(?:\s*_\s*(\{[^{}]*\}|\\?[A-Za-z0-9]+))?"
    r"(?:\s*\^\s*(\{[^{}]*\}|\\?[A-Za-z0-9]+))?"
)
_SUP_BRACE = re.compile(r"\^\s*\{([^{}]*)\}")
_SUP_BARE = re.compile(r"\^\s*([A-Za-z0-9]+)")
_SUB_BRACE = re.compile(r"_\s*\{([^{}]*)\}")
_SUB_BARE = re.compile(r"_\s*([A-Za-z0-9]+)")
_BRACES = re.compile(r"[{}]")
_ORDINAL = {
    "2": "square",
    "3": "cube",
    "4": "fourth",
    "5": "fifth",
    "6": "sixth",
    "7": "seventh",
    "8": "eighth",
    "9": "ninth",
}


def _speak_math(expr: str, mode: str) -> str:
    """Speak one math expression (the ``$…$`` contents) — the v1 pure-Python
    heuristic. Wrappers and accents unfold inside the same fixpoint loop as
    the structural commands (``\\frac`` innermost-out so nesting works) —
    stripping an operand's inner braces is what lets ``\\frac{\\hat{x}}{y}``
    match the brace-free fraction grammar at all — then named macros and
    greek, then ``^``/``_``, then bare symbols. Anything unrecognised is
    left as the word it names (``\\foo`` → "foo") rather than the letter
    "backslash"."""
    t = expr.strip()
    full = mode == "full"

    def _frac(m: re.Match[str]) -> str:
        if full:
            return (
                f" the fraction with numerator {m.group(1)} "
                f"and denominator {m.group(2)} "
            )
        return f" {m.group(1)} over {m.group(2)} "

    def _bigop(m: re.Match[str]) -> str:
        op = _BIGOP_WORDS[m.group(1)]
        lo = m.group(2) and m.group(2).strip("{}").strip()
        hi = m.group(3) and m.group(3).strip("{}").strip()
        if lo and hi:
            return f" {op} from {lo} to {hi} of "
        if lo:
            return f" {op} over {lo} of "
        if hi:
            return f" {op} to {hi} of "
        return f" {op} of "

    def _accent(m: re.Match[str]) -> str:
        name, inner = m.group(1), m.group(2)
        if name in _ACCENT_PREFIX:
            return f" {_ACCENT_PREFIX[name]} {inner} "
        return f" {inner} {_ACCENT_POSTFIX[name]} "

    prev = None
    while prev != t:
        prev = t
        # Unwrap \mathrm{…} etc. and unfold accents first — both strip an
        # operand's inner braces, so a formatted or accented operand
        # (\frac{1}{\mathrm{RT}}, \frac{\hat{x}}{y}) still matches the
        # brace-free _FRAC grammar and the bigop limits.
        t = _UNWRAP.sub(r"\1", t)
        t = _ACCENT.sub(_accent, t)
        t = _ACCENT_BARE.sub(_accent, t)
        t = _BIGOP_LIM.sub(_bigop, t)
        if not full:
            t = re.sub(r"\^\s*\{2\}", " squared ", t)
            t = re.sub(r"\^\s*\{3\}", " cubed ", t)
        t = _SUP_BRACE.sub(r" to the power of \1 ", t)
        t = _SUB_BRACE.sub(r" sub \1 ", t)
        t = _FRAC.sub(_frac, t)
        t = _BINOM.sub(r" \1 choose \2 ", t)
        t = _SQRT_OPT.sub(
            lambda m: (
                f" the {_ORDINAL.get(m.group(1).strip(), m.group(1).strip() + 'th')} root of {m.group(2)} "
            ),
            t,
        )
        t = _SQRT.sub(r" the square root of \1 ", t)
    t = _SQRT_BARE.sub(r" the square root of \1 ", t)
    t = _UNWRAP.sub(r" \1 ", t)
    # Residual accents — e.g. a bare-token bigop limit (_\hat) a braced
    # operand could not carry through the loop.
    t = _ACCENT.sub(_accent, t)
    t = _ACCENT_BARE.sub(_accent, t)

    t = _GROUPING_CMD.sub(" ", t)
    t = _SPACING_CMD.sub(" ", t)
    t = _BEGIN_END.sub(" ", t)
    for name in sorted(_MACRO_WORDS, key=len, reverse=True):
        t = re.sub(rf"\\{name}(?![A-Za-z])", f" {_MACRO_WORDS[name]} ", t)
    t = re.sub(
        r"\\([a-zA-Z]+)",
        lambda m: (
            f" {_GREEK[m.group(1)]} " if m.group(1) in _GREEK else f" {m.group(1)} "
        ),
        t,
    )
    if not full:
        t = re.sub(r"\^\s*\{2\}|\^2(?![\w}])", " squared ", t)
        t = re.sub(r"\^\s*\{3\}|\^3(?![\w}])", " cubed ", t)
    t = _SUP_BRACE.sub(r" to the power of \1 ", t)
    t = _SUP_BARE.sub(r" to the power of \1 ", t)
    t = _SUB_BRACE.sub(r" sub \1 ", t)
    t = _SUB_BARE.sub(r" sub \1 ", t)
    for sym, word in _MATH_SYMBOL_WORDS:
        t = t.replace(sym, word)
    t = _BACKSLASH.sub(" ", t)
    if full:
        t = t.replace("(", " open parenthesis ").replace(")", " close parenthesis ")
        t = t.replace("[", " open bracket ").replace("]", " close bracket ")
    else:
        t = re.sub(r"[()\[\]]", " ", t)
    t = _BRACES.sub(" ", t)
    return _WS.sub(" ", t).strip()


def _math_override(inner: str, lexicon: dict[str, str] | None) -> str | None:
    """The per-equation author override for ``inner`` (a ``$…$`` span's raw
    contents), or ``None``.

    The pronunciation-lexicon pattern applied per equation: the lexicon is
    keyed by the **original TeX** — ``{"e^{-E/RT}": "e to the minus E over
    R T"}`` in the personal lexicon file or the draft's ``meta.pronunciation``
    — so an author names the expression as written and the override wins over
    the heuristic. Keys compare whitespace-INSENSITIVELY on both sides (all
    spaces dropped: TeX spaces are layout, not content, and a wrapped source
    line may space an expression differently from the prose it sits in).
    This lookup MUST run before TeX conversion: after ``_speak_math`` the
    expression is words, and no lexicon key could ever match it.
    """
    if not lexicon:
        return None
    norm = "".join(inner.split())
    if not norm:
        return None
    for key, spoken in lexicon.items():
        if "".join(str(key).split()) == norm:
            return str(spoken)
    return None


def _speak_math_spans(t: str, mode: str, lexicon: dict[str, str] | None = None) -> str:
    """Replace ``$$…$$`` / ``$…$`` spans with their spoken form — the author's
    lexicon override when one names the raw expression, else the heuristic."""

    def _display(m: re.Match[str]) -> str:
        inner = m.group(0)[2:-2]
        if override := _math_override(inner, lexicon):
            return f" equation, {override}, "
        return f" equation, {_speak_math(inner, mode)}, "

    def _inline(m: re.Match[str]) -> str:
        inner = m.group(0)[1:-1]
        if override := _math_override(inner, lexicon):
            return f" {override} "
        return f" {_speak_math(inner, mode)} "

    t = _DISPLAY_MATH.sub(_display, t)
    return _INLINE_MATH.sub(_inline, t)


@dataclass(frozen=True, slots=True)
class NarrationSegment:
    """One speakable span: the text, who narrates it, its source kind (which
    drives the leading pause — headings breathe longer), and an optional
    per-segment trailing-silence override."""

    text: str
    voice: str
    lang: str
    kind: str
    #: Seconds of silence after this segment, overriding the stitcher's
    #: kind-based default (``None`` = use that default). A content/markup
    #: property of the segment, not a synth knob — e.g. the news lead-in
    #: stamps a wider beat between wire stories.
    gap_after: float | None = None


def speakable(
    text: str, *, math_speech: str = "brief", lexicon: dict[str, str] | None = None
) -> str:
    """Strip draft markup so the ear gets clean prose.

    Handles/citations vanish; a ``[text](target)`` display link keeps only
    its anchor (the reading brief's cluster links ride that form — the page
    shows the link, the ear hears the thread name); math renders per
    ``math_speech`` (``skip`` → a display "equation" cue + inline math
    dropped, ``brief`` → the compact heuristic, ``full`` → the verbose
    heuristic), with a per-equation author override winning whenever
    ``lexicon`` names the raw TeX (see :func:`_math_override`); emphasis
    markers are unwrapped; whitespace collapses.
    """
    t = _ESCAPED_DOLLAR.sub(_DOLLAR_PLACEHOLDER, text)
    t = _MD_LINK.sub(r"\1", t)
    t = _REF.sub("", t)
    mode = _math_speech_mode(math_speech)
    if mode == "skip":
        t = _DISPLAY_MATH.sub(" equation, ", t)
        t = _INLINE_MATH.sub("", t)
    else:
        t = _speak_math_spans(t, mode, lexicon)
    t = _CODE.sub(r"\1", t)
    t = _BOLD.sub(r"\1", t)
    t = _ITALIC.sub(r"\1", t)
    t = _SUBSUP.sub("", t)
    t = _BACKSLASH.sub(" ", t)
    t = _CARET.sub("", t)
    t = t.replace(_DOLLAR_PLACEHOLDER, "$")
    return _WS.sub(" ", t).strip()


def speakable_markdown(
    text: str, *, math_speech: str = "brief", lexicon: dict[str, str] | None = None
) -> str:
    """Clean a *markdown* block for the ear: resolve links to their anchor text,
    drop bare URLs, strip heading/list markers, then run the draft
    :func:`speakable` cleanup (emphasis / code / handles / math — rendered per
    ``math_speech``, per-equation lexicon overrides honoured). The prose path
    for non-draft producers — the news briefing is markdown, not draft chunks."""
    t = _MD_LINK.sub(r"\1", text)
    t = _BARE_URL.sub("", t)
    t = _HEADING.sub("", t)
    t = _BULLET.sub("", t)
    return speakable(t, math_speech=math_speech, lexicon=lexicon)


def close_sentence(text: str) -> str:
    """Give a spoken span a terminal period when it ends on a word/digit (or a
    closing quote/bracket right after one). A headline-style list item —
    ``…ahead of the UN General Assembly`` — otherwise reads with a rising,
    unfinished cadence and no sentence break; the period lets the voice drop
    and pause before the next item. Spans already ending in punctuation (``.``
    ``!`` ``?`` ``:`` ``;`` ``,`` ``…``) are returned unchanged."""
    stripped = text.strip()
    core = stripped.rstrip(_TRAILING_CLOSERS)
    if core and (core[-1].isalnum() or core[-1] == "%"):
        return stripped + ("。" if _is_cjk(core[-1]) else ".")
    return stripped


def markdown_blocks(text: str) -> list[tuple[str, str]]:
    """Split markdown prose into ``(kind, block)`` narration units.

    Blocks split on blank lines; a block whose first line is a heading (``#``)
    is a ``heading``. A block containing list-item lines is further split into
    one ``item`` per bullet/number (continuation lines that don't open a new
    item stay with theirs); any lines *before* the first item — a
    ``**Lead-in:**`` line glued to its list — form their own ``para``. Every
    other block is a ``para``. Markup is left intact; :func:`markdown_segments`
    strips it."""
    out: list[tuple[str, str]] = []
    for raw in re.split(r"\n\s*\n", text.strip()):
        block = raw.strip()
        if not block:
            continue
        if block.startswith("#"):
            out.append(("heading", block))
            continue
        lines = block.split("\n")
        if not any(_LIST_LINE.match(ln) for ln in lines):
            out.append(("para", block))
            continue
        preamble: list[str] = []
        items: list[list[str]] = []
        for ln in lines:
            if _LIST_LINE.match(ln):
                items.append([ln])
            elif items:
                items[-1].append(ln)
            else:
                preamble.append(ln)
        if preamble:
            out.append(("para", "\n".join(preamble).strip()))
        out.extend(("item", "\n".join(item).strip()) for item in items)
    return out


#: Fullwidth ASCII (U+FF01–FF5E) → ASCII (U+21–7E) is a constant −0xFEE0 shift.
_FULLWIDTH_ASCII_OFFSET = 0xFEE0


def _is_cjk(ch: str) -> bool:
    """A char that a Latin/espeak voice cannot read: CJK symbols/punctuation,
    kana + the kana-adjacent scripts in the U+3000–33FF band (Bopomofo,
    katakana phonetic ext, CJK strokes, enclosed/compat CJK), CJK Han (main +
    ext-A + compat, and astral ext-B+), and the fullwidth/halfwidth forms —
    but **not** fullwidth ASCII (U+FF01–FF5E), which is Latin letters / digits /
    punctuation the base voice reads once folded (see :func:`_fold_fullwidth`)."""
    o = ord(ch)
    if 0xFF01 <= o <= 0xFF5E:
        return False  # fullwidth Latin/ASCII — belongs to the base voice
    return (
        0x3000 <= o <= 0x33FF
        or 0x3400 <= o <= 0x9FFF
        or 0xF900 <= o <= 0xFAFF
        or 0xFF00 <= o <= 0xFFEF
        or 0x20000 <= o <= 0x2FA1F
    )


def _has_kana(s: str) -> bool:
    """True if ``s`` contains hiragana/katakana (U+3040–30FF) or the katakana
    phonetic extensions (U+31F0–31FF, Ainu) — unambiguously Japanese, so the
    run routes to ``ja`` regardless of the CJK-lang default."""
    return any(0x3040 <= ord(c) <= 0x30FF or 0x31F0 <= ord(c) <= 0x31FF for c in s)


def _fold_fullwidth(s: str) -> str:
    """Fold fullwidth ASCII (U+FF01–FF5E) to plain ASCII so the base (Latin)
    voice reads ``ＡＢＣ１２３`` as ``ABC123`` instead of it being handed to a
    CJK voice and misvoiced."""
    return "".join(
        chr(ord(c) - _FULLWIDTH_ASCII_OFFSET) if 0xFF01 <= ord(c) <= 0xFF5E else c
        for c in s
    )


def _resolve_cjk(voice: Any, lang: Any) -> tuple[str, str]:
    """Reconcile the per-chunk CJK ``(voice, lang)`` routing pair so the two
    always agree — a voice must speak the language it is tagged with, else the
    text is phonemized in one language and spoken by another (garbage / a hard
    synth failure).

    ``meta.cjk_voice`` / ``meta.cjk_lang`` are independent knobs, so a chunk may
    set only one. Resolution (values coerced to ``str``; empty / ``None`` →
    "unset"):

    - neither → the default pair (``ja`` / ``jf_alpha``, the live Japanese cast);
    - only ``lang`` → that language's default voice (a Chinese draft that sets
      ``cjk_lang='cmn'`` alone now gets ``zf_xiaoxiao``, not the Japanese
      default — the bug this fixes);
    - only ``voice`` → the language that voice speaks;
    - both, but disagreeing → ``lang`` wins (the explicit routing intent) and its
      default voice replaces the mismatched one.

    An unknown voice / lang falls back to the default rather than raising — a
    typo must not fail a whole cast mid-render (the draft handler validates
    ``voice``/``lang`` on write; this is the render-time backstop).
    """
    from precis.tts import voices as _voices

    v = str(voice) if voice else None
    ln = str(lang) if lang else None
    if v is None and ln is None:
        return _DEFAULT_CJK_VOICE, _DEFAULT_CJK_LANG
    if v is None:
        assert ln is not None  # narrowed by the guard above
        return (_voices.default_voice_for_lang(ln) or _DEFAULT_CJK_VOICE), ln
    if ln is None:
        return v, (_voices.lang_for_voice(v) or _DEFAULT_CJK_LANG)
    if _voices.lang_for_voice(v) == ln:
        return v, ln
    return (_voices.default_voice_for_lang(ln) or _DEFAULT_CJK_VOICE), ln


def split_by_script(
    text: str,
    *,
    base_voice: str,
    base_lang: str,
    cjk_voice: str | None = None,
    cjk_lang: str | None = None,
    kana_voice: str | None = None,
) -> list[tuple[str, str, str]]:
    """Split ``text`` into ``(text, voice, lang)`` spans on CJK boundaries.

    The fix for the "unknown Japanese character" symptom: a Latin (espeak) voice
    has no reading for kana/kanji, so a Japanese run inside an English block must
    be handed to a Japanese voice/engine instead. A contiguous CJK run becomes a
    ``(cjk_voice, cjk_lang)`` span (kana ⇒ ``ja`` unambiguously; Han-only ⇒ the
    ``cjk_lang`` default); everything else keeps ``(base_voice, base_lang)``.
    Adjacent same-``(voice, lang)`` spans coalesce.

    Pure single-script text (the overwhelmingly common case — every English
    briefing / meditation) returns a single unchanged base span, so this is a
    no-op there and the existing segment output is byte-identical.

    ``cjk_voice`` / ``cjk_lang`` are reconciled through :func:`_resolve_cjk`, so
    a caller may pass only one (e.g. ``cjk_lang='cmn'``) and get a coherent
    voice↔lang pair rather than the Japanese default voice mislabelled Chinese.

    ``kana_voice`` overrides the Japanese voice used for a kana run inside a
    non-Japanese (e.g. Chinese-default) block; when unset it derives from the
    voices catalogue's ``ja`` default rather than a hardcoded id. A block that
    is itself Japanese (``cjk_lang == 'ja'``) uses ``cjk_voice`` throughout.
    """
    cjk_voice, cjk_lang = _resolve_cjk(cjk_voice, cjk_lang)
    if not any(_is_cjk(c) for c in text):
        return [(_fold_fullwidth(text), base_voice, base_lang)]

    runs: list[tuple[bool, list[str]]] = []
    for ch in text:
        flag = _is_cjk(ch)
        if runs and runs[-1][0] == flag:
            runs[-1][1].append(ch)
        else:
            runs.append((flag, [ch]))

    if cjk_lang == "ja":
        ja_voice = cjk_voice
    else:
        from precis.tts import voices as _voices

        ja_voice = (
            kana_voice or _voices.default_voice_for_lang("ja") or _DEFAULT_CJK_VOICE
        )
    spans: list[tuple[str, str, str]] = []
    for is_cjk, chars in runs:
        s = "".join(chars).strip()
        if not s:
            continue
        if not is_cjk:
            spans.append((_fold_fullwidth(s), base_voice, base_lang))
        elif _has_kana(s):
            spans.append((s, ja_voice, "ja"))
        else:
            spans.append((s, cjk_voice, cjk_lang))

    merged: list[tuple[str, str, str]] = []
    for s, v, ln in spans:
        if merged and merged[-1][1] == v and merged[-1][2] == ln:
            merged[-1] = (f"{merged[-1][0]} {s}", v, ln)
        else:
            merged.append((s, v, ln))
    return merged


def markdown_segments(
    text: str,
    *,
    voice: str,
    lang: str,
    lexicon: dict[str, str] | None = None,
    cjk_voice: str | None = None,
    cjk_lang: str | None = None,
    kana_voice: str | None = None,
    math_speech: str = "brief",
    episode_date: date | None = None,
    store: Any = None,
) -> list[NarrationSegment]:
    """Split markdown prose into speakable narration segments — one per block,
    and one per *list item* inside a list block.

    Units come from :func:`markdown_blocks`: a heading (``#``) block becomes a
    ``heading`` segment (longer leading pause), each bullet/numbered line an
    ``item`` segment (so the stitcher's inter-segment silence separates wire
    headlines, and :func:`close_sentence` gives an unpunctuated item its
    terminal period), the rest ``para``. Markup is stripped via
    :func:`speakable_markdown` and the lexicon applied; empty blocks and blocks
    with nothing speakable (no letter/digit left after stripping — e.g. a
    ``---`` horizontal rule) drop out. Single-voice base (no per-chunk meta,
    unlike a draft), but a block mixing scripts is split by
    :func:`split_by_script` so a Japanese span inside an English cast is voiced
    natively — the news-briefing producer and the Japanese reading cast both
    render through this."""
    segments: list[NarrationSegment] = []
    blocks = [
        (
            kind,
            apply_lexicon(
                speakable_markdown(block, math_speech=math_speech, lexicon=lexicon),
                lexicon,
            ),
        )
        for kind, block in markdown_blocks(text)
    ]
    cached = _cached_chemistry(store, "\n".join(block for _, block in blocks))
    for kind, block in blocks:
        spoken = speak_chemistry(block, cached=cached)
        if kind == "item":
            spoken = close_sentence(spoken)
        if not _HAS_VOICE.search(spoken):
            continue
        for seg_text, seg_voice, seg_lang in split_by_script(
            spoken,
            base_voice=voice,
            base_lang=lang,
            cjk_voice=cjk_voice,
            cjk_lang=cjk_lang,
            kana_voice=kana_voice,
        ):
            seg_text = verbalize_text(
                seg_text, lang=seg_lang, episode_date=episode_date
            )
            if not _HAS_VOICE.search(seg_text):
                continue
            segments.append(
                NarrationSegment(
                    text=seg_text, voice=seg_voice, lang=seg_lang, kind=kind
                )
            )
    return segments


def apply_lexicon(text: str, lexicon: dict[str, str] | None) -> str:
    """Substitute pronunciation respellings for surface forms (whole-word,
    case-insensitive, longest-first so 'arXiv' wins over 'ar'). The abbrev-
    class pronunciation layer — out-of-band, prose stays clean."""
    if not lexicon:
        return text
    for surface in sorted(lexicon, key=len, reverse=True):
        text = re.compile(rf"\b{re.escape(surface)}\b", re.IGNORECASE).sub(
            lexicon[surface].replace("\\", r"\\"), text
        )
    return text


def load_personal_lexicon(path: str | None = None) -> dict[str, str]:
    """The cross-draft pronunciation base — ``{surface: respelling}`` JSON at
    ``PRECIS_LEXICON_FILE`` (or ``path``). Words you say the same in *every*
    draft (your name, "precis", "arXiv") live here so you teach them once.
    Empty + forgiving: unset / missing / malformed → ``{}``."""
    import json
    import os
    from pathlib import Path

    p = path or os.environ.get("PRECIS_LEXICON_FILE")
    if not p:
        return {}
    try:
        data = json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items()}


def resolve_lexicon(
    ref: Any, *, personal: dict[str, str] | None = None
) -> dict[str, str]:
    """Merge the two-level pronunciation lexicon for a draft.

    Personal (cross-draft base) UNDER the draft's own overrides — ``ref.meta``
    ``pronunciation`` dict, per-document like abbrevs but a dedicated free
    lexicon (so it covers names/words that aren't glossary terms). Per-draft
    wins on a clash.
    """
    merged: dict[str, str] = dict(personal or {})
    draft_lex = (getattr(ref, "meta", None) or {}).get("pronunciation")
    if isinstance(draft_lex, dict):
        merged.update({str(k): str(v) for k, v in draft_lex.items()})
    return merged


def _cached_chemistry(store: Any, text: str) -> dict[tuple[str, str], list[str]]:
    lookup = getattr(store, "narration_chem_synonyms", None)
    return lookup(text) if lookup is not None and text else {}


def render_narration(
    store: Any,
    ref: Any,
    *,
    default_voice: str,
    default_lang: str,
    lexicon: dict[str, str] | None = None,
    math_speech: str | None = None,
    episode_date: date | None = None,
) -> list[NarrationSegment]:
    """Walk a draft in reading order → the voice score.

    Per-chunk ``meta.voice`` / ``meta.lang`` win over the defaults; empty /
    skipped chunks and chunks with nothing speakable (no letter/digit left
    after stripping — e.g. a ``---`` horizontal-rule chunk) drop out. A
    draft-level default can be threaded via the ``default_*`` args (e.g. from
    doc-class defaults or the draft's own meta); ``math_speech`` resolves the
    same way (per-chunk ``meta.math_speech`` > the draft's
    ``ref.meta.math_speech`` > the call default > ``brief``).
    """
    ref_mode = (getattr(ref, "meta", None) or {}).get("math_speech")
    segments: list[NarrationSegment] = []
    chunks = []
    for c in store.drafts.reading_order(ref.id):
        if c.chunk_kind in _SKIP_KINDS:
            continue
        meta = c.meta or {}
        mode = _math_speech_mode(meta.get("math_speech") or ref_mode or math_speech)
        chunks.append(
            (
                c,
                apply_lexicon(
                    speakable(c.text or "", math_speech=mode, lexicon=lexicon),
                    lexicon,
                ),
            )
        )
    cached = _cached_chemistry(store, "\n".join(block for _, block in chunks))
    for c, block in chunks:
        meta = c.meta or {}
        spoken = speak_chemistry(block, cached=cached)
        if not _HAS_VOICE.search(spoken):
            continue
        for seg_text, seg_voice, seg_lang in split_by_script(
            spoken,
            base_voice=str(meta.get("voice") or default_voice),
            base_lang=str(meta.get("lang") or default_lang),
            cjk_voice=meta.get("cjk_voice"),
            cjk_lang=meta.get("cjk_lang"),
            kana_voice=meta.get("kana_voice"),
        ):
            seg_text = verbalize_text(
                seg_text, lang=seg_lang, episode_date=episode_date
            )
            if not _HAS_VOICE.search(seg_text):
                continue
            segments.append(
                NarrationSegment(
                    text=seg_text,
                    voice=seg_voice,
                    lang=seg_lang,
                    kind=c.chunk_kind,
                )
            )
    return segments
