"""LaTeX export for the ``draft`` kind — the Tier-B export path.

A draft lives as ordered ``chunks`` in Postgres (canonical, editable).
*Export* is a one-way resolution pass rendering those chunks into a
compilable LaTeX project; the output is **disposable, not editable**
(re-export from the draft, never hand-edit the .tex) — which is what
lets every block carry a machine label: ``\\label{chunk:<handle>}``,
with an intra-draft ``[¶h]`` cross-ref becoming ``\\cref{chunk:h}``;
``[§slug~n]``/bare ``paper:slug~n`` citations become ``\\cite{slug}``
with a generated ``refs.bib`` (DOI/arXiv included when known); every
defined abbreviation becomes a ``\\newacronym`` with each surface
occurrence a glossary call (first use expands, later uses abbreviate,
with a page-number "where it occurs" list) — later uses also wrapped
in a non-printing ``\\pdftooltip`` so hovering reveals the full term
(the PDF analogue of the web reader's popup). A paragraph chunk whose
ENTIRE text is one ``$$…$$`` span is a **standalone display equation**
(:func:`_standalone_equation`): it exports as a numbered ``equation``
environment, and an existing ``[dc<id>]`` cross-ref to that chunk
auto-resolves — via the SAME :func:`_draft_xref`/cleveref machinery
every other chunk cross-ref already uses — to "Eq. (N)"
(``preamble.tex``'s ``\\crefname`` for ``equation``); no new authoring
syntax. A trailing ``*`` right after the closing ``$$`` opts a chunk
out of numbering (the LaTeX ``equation``/``equation*`` convention).

Produces the *project files* (``main.tex``+``refs.bib``+copied
``preamble.tex``). Compiling them (latexmk+biber+makeglossaries) and
the post-compile LLM repair loop are a separate increment; so is the
Word/pandoc path.
"""

from __future__ import annotations

import html
import json
import re
import shutil
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unicodedata import normalize
from urllib.parse import quote

from pylatexenc.latexencode import (
    RULE_DICT,
    UnicodeToLatexConversionRule,
    UnicodeToLatexEncoder,
    get_builtin_uni2latex_dict,
)

from precis.export import _abbrev, note_export_lint, progress, walker
from precis.export._data_package import (
    SECTION_TITLE as _DATA_PACKAGE_SECTION_TITLE,
)
from precis.export._data_package import (
    SIDECAR_NAME as _DATA_PACKAGE_SIDECAR_NAME,
)
from precis.export._data_package import (
    DataPackageFigure,
    collect_entry,
    header_lines,
    sidecar_json,
    table_lines,
    verify_snapshot,
)
from precis.export._nanopub_appendix import (
    SECTION_TITLE as _NANOPUB_SECTION_TITLE,
)
from precis.export._nanopub_appendix import (
    published_claim_entries,
)
from precis.export._patent_cite import (
    render_paper_inline_citation,
    render_patent_citation,
)
from precis.export._provenance_strip import (
    _neutralise,
    record_title,
    strip_provenance_handles,
)
from precis.export._retraction_marks import RetractionMarks
from precis.export._trust_marks import (
    UNSUPPORTED_MARK_TEXT,
    mark_text,
    record_override_event,
    unverified_claims_entries,
)
from precis.nanopub import pin_lint
from precis.utils import adsorbate_star, handle_registry, mentions
from precis.utils.authors import build_byline
from precis.utils.draft_markup import DRAFT_CITE_PATTERN
from precis.utils.paper_links import doi_url, uol_url
from precis.utils.record_cite import record_type_of
from precis.utils.workspace import Workspace

if TYPE_CHECKING:
    from precis.store import Store
    from precis.store.protocols import RefLookupStore

#: ``meta.workspace.doc_type`` value that switches export into patent-spec
#: mode: prior-art rendered in-text, no ``\cite`` / no bibliography.
_PATENT_DOC_TYPE = "patent"

#: ``meta.workspace.doc_type`` value that switches export onto the
#: packaged ``poster.tex`` A0 beamerposter template: sections become
#: ``block``s packed into three stretch columns by each heading's
#: ``meta.poster_column`` hint; branding comes from the resolved
#: :mod:`precis.export.poster_profile`, injected as ``\definecolor`` role
#: values + a logo strip before ``\begin{document}``.
_POSTER_DOC_TYPE = "poster"

#: Closed allowlist of biblatex styles an export may select (``bib_style=`` /
#: ``meta.workspace.style``). Keys are what callers may pass (canonical names
#: plus short aliases, matched case-insensitively); values are the canonical
#: biblatex style substituted for the ``style=numeric-comp`` token in
#: ``preamble.tex``. The values are the only strings ever written into LaTeX
#: — an unlisted request keeps the default, so an unvetted string is never
#: interpolated. ``chem-rsc`` / ``chem-acs`` (biblatex-chem) and ``nature``
#: (biblatex-nature) are installed on the export host alongside the default.
_BIB_STYLE_DEFAULT = "numeric-comp"
_BIB_STYLES: dict[str, str] = {
    "numeric-comp": "numeric-comp",
    "chem-rsc": "chem-rsc",
    "rsc": "chem-rsc",
    "chem-acs": "chem-acs",
    "acs": "chem-acs",
    "nature": "nature",
}
_BIB_STYLE_TOKEN = "style=numeric-comp"

#: reMarkable-2 page profile injected after the preamble in send-to-tablet
#: mode: a page geometry matching the device screen (1404×1872 px @226 dpi ≈
#: 157.6×209.6 mm) with a wide outer margin for pen annotation, and a touch
#: more line spacing for e-ink legibility. ``\geometry`` re-invokes the
#: already-loaded geometry package, overriding the preamble's default margins.
_REMARKABLE_GEOMETRY = (
    "% ── reMarkable 2 page profile (send-to-tablet export) ──\n"
    "\\geometry{paperwidth=157.6mm,paperheight=209.6mm,"
    "top=10mm,bottom=14mm,left=22mm,right=2mm,heightrounded}\n"
    "\\linespread{1.08}"
)

# The input blocks supported by the export fonts and core TeX commands.
ALLOWED_RANGES = (
    (0x0000, 0x007F),  # ASCII
    (0x00A0, 0x00FF),  # Latin-1 Supplement
    (0x0100, 0x017F),  # Latin Extended-A
    (0x0180, 0x024F),  # Latin Extended-B
    (0x0370, 0x03FF),  # Greek and Coptic
    (0x2000, 0x206F),  # General Punctuation
    (0x2100, 0x214F),  # Letterlike Symbols
    (0x2190, 0x21FF),  # Arrows
    (0x2200, 0x22FF),  # Mathematical Operators
)

# pylatexenc also targets font encodings and packages absent from the
# preamble. Only use mappings whose commands are supplied by LaTeX,
# Latin Modern/fontspec, amsmath or amssymb.
_CORE_COMMANDS = frozenset({
    "AE", "DJ", "H", "L", "NG", "O", "OE", "ae", "c", "dj", "i", "k", "l", "ng", "o", "oe",
    "r", "ss", "u", "v", "acute", "ddot", "mathbb", "mathfrak", "ensuremath", "mathbin",
    "textsc", "Gamma", "Delta", "Theta", "Lambda", "Xi", "Pi", "Sigma", "Upsilon", "Phi",
    "Psi", "Omega", "alpha", "beta", "gamma", "delta", "epsilon", "varepsilon", "zeta",
    "eta", "theta", "vartheta", "iota", "kappa", "varkappa", "lambda", "mu", "nu", "xi",
    "pi", "varpi", "rho", "varrho", "sigma", "varsigma", "tau", "upsilon", "phi", "varphi",
    "chi", "psi", "omega", "aleph", "approx", "approxeq", "asymp", "angle", "backepsilon",
    "bullet", "cap", "cdot", "cdots", "circ", "cong", "coprod", "cup", "dagger", "diamond",
    "div", "ell", "equiv", "exists", "forall", "geq", "gg", "hbar", "in", "infty", "int",
    "leq", "ll", "mid", "mp", "nabla", "neq", "ni", "not", "notin", "odot", "oint",
    "ominus", "oplus", "otimes", "parallel", "partial", "perp", "pm", "prec", "preceq",
    "prod", "propto", "sim", "simeq", "sqrt", "star", "subset", "subseteq", "succ",
    "succeq", "sum", "supset", "supseteq", "times", "top", "varnothing", "vdots", "vee",
    "wedge", "wp", "wr", "Downarrow", "Leftarrow", "Leftrightarrow", "Rightarrow",
    "Uparrow", "Updownarrow", "downarrow", "hookleftarrow", "hookrightarrow", "leftarrow",
    "leftrightarrow", "longleftarrow", "longleftrightarrow", "longrightarrow", "mapsto",
    "nearrow", "nwarrow", "rightarrow", "searrow", "swarrow", "uparrow", "updownarrow",
    "enskip", "hspace", "kern", "nolinebreak", "quad", "quotedblbase", "quotesinglbase",
    "guillemotleft", "guillemotright", "guilsinglleft", "guilsinglright", "textasciiacute",
    "textasciidieresis", "textasciimacron", "textasteriskcentered", "textbrokenbar",
    "textbullet", "textcent", "textcopyright", "textcurrency", "textdagger",
    "textdaggerdbl", "textdegree", "textdiv", "textellipsis", "textemdash", "textendash",
    "texteuro", "textexclamdown", "textlnot", "textmu", "textonehalf", "textonequarter",
    "textonesuperior", "textordfeminine", "textordmasculine", "textparagraph",
    "textperiodcentered", "textperthousand", "textquestiondown", "textquotedblleft",
    "textquotedblright", "textquoteleft", "textquoteright", "textregistered",
    "textsection", "textsterling", "textthreequarters", "textthreesuperior", "texttimes",
    "texttrademark", "texttwosuperior", "textyen", "textleftarrow", "textrightarrow",
    "textuparrow", "textdownarrow",
})  # fmt: skip
_CORE_UNICODE = {
    code: tex
    for code, tex in get_builtin_uni2latex_dict().items()
    if (0xA0 <= code <= 0x3FF or 0x1E00 <= code <= 0x2BFF)
    and ("\\ensuremath{" in tex or not re.match(r"\\(?:acute|ddot|Upsilon)\b", tex))
    and set(re.findall(r"\\([A-Za-z]+)", tex)) <= _CORE_COMMANDS
    and not re.search(r"(?<!\\)[#$%&]", tex)
    # Admit mapped symbols as well as the named blocks. Literal
    # transliterations and empty-command rules outside the blocks have
    # no rendering guarantee (e.g. unsupported script lookalikes).
    and (re.search(r"\\", tex) or any(lo <= code <= hi for lo, hi in ALLOWED_RANGES))
}

_U2L = UnicodeToLatexEncoder(
    conversion_rules=[UnicodeToLatexConversionRule(RULE_DICT, _CORE_UNICODE)],
    non_ascii_only=True,
    unknown_char_policy="keep",
    unknown_char_warning=False,
)
# Cache the approved translations. Normalize complete spans before lookup.
_UNICODE_TEX = {code: _U2L.unicode_to_latex(chr(code)) for code in _CORE_UNICODE}

# ── inline grammar (shared atoms; mirrors precis_web.linkify) ──────────
# The same superset the reader highlights: bracket/sigil forms ∪ bare
# ``kind:ref`` mentions. Built from the single-sourced atoms in
# ``mentions`` so the exporter can never drift from the parser/linkifier.
_COMBINED = re.compile(
    mentions.AUTHORING_PATTERN.pattern
    + "|"
    + mentions.DISPLAY_LINK_PATTERN.pattern
    + "|"
    + mentions.BARE_BRACKET_REF_PATTERN.pattern
    + "|"
    + r"(?P<ref>"
    + mentions.REF_PATTERN.pattern
    + r")"
    + "|"
    + r"(?P<bare_conv>"
    + mentions.BARE_CONV_PATTERN.pattern
    + r")"
    + "|"
    + r"(?P<bare_paper>"
    + mentions.BARE_PAPER_PATTERN.pattern
    + r")"
    + "|"
    + r"(?P<bcite>"
    + mentions.BARE_CITABLE_PATTERN.pattern
    + r")"
)

#: LaTeX-only grammar: ``_COMBINED`` plus a ``rawcite`` alternative — a pasted
#: "raw citation" line: a bare paper/patent handle copied from search/get
#: output into the body, followed on the same line by its verbatim citation
#: text (``pa57151 Kwangsoo Kim et al., Chem. Eng. J. 2026. …``). The whole
#: line resolves to a real ``\cite`` so the PDF shows the bibliography mark,
#: not the raw handle and text (gr606570). The match is line-anchored
#: (chunk start or after ``\n``, an optional list/quote marker allowed) and
#: the tail — the pasted citation text — is MANDATORY and must carry real
#: citation evidence, so a handle leading ordinary prose keeps its sentence
#: instead of being silently superseded (td607624): the tail may not open
#: with a lowercase word or digit (a pasted citation leads with an author
#: name or ``(`` — ``reports``/``shows`` fail the gate; a ``van der Waals``
#: paste degrades to literal text rather than risking prose deletion),
#: ``et al.`` counts only in citation position (followed by ``,``/``;``/``:``
#: or a year — never by a verb), and a year counts only punctuation-wrapped
#: (``J. 2026,`` / ``(2020)`` / ``, 2026.`` — a bare ``the 2026 dataset`` or
#: ``results in 2026.`` does not). Failures fall through to ``bcite``, which
#: cites the handle and leaves the text. A ``[`` ends the swallow so a
#: bracketed ref inside the line survives. Kept out of ``_COMBINED`` (docx
#: shares it) — the docx reader keeps bare handles literal by contract. The
#: ``rawcite`` alternative LEADS the alternation: at a line-start pasted
#: citation the bare-handle ``bcite`` arm inside ``_COMBINED`` would
#: otherwise match just the handle (alternation is ordered) and leave the
#: citation text in prose.
_COMBINED_BODY = re.compile(
    r"(?:\A|(?<=\n))[ \t]*(?:(?:[-*+]|\d{1,3}[.)])[ \t]+|>[ \t]*)?"
    + r"(?P<rawcite>(?:pa|pc|pk|pt)\d+(?:~\d+(?:\.\.\d+)?)?"
    + r"[ \t]+(?![a-z\d\s])[^\n\[]*?"
    + r"(?:\bet\ al\.[ \t]*(?=[,;:]|[(][ \t]*(?:19|20)\d{2}|(?:19|20)\d{2})"
    + r"|[(.,;:][ \t]*(?:19|20)\d{2}[a-z]?(?=[ \t]*[).,;:\n]|[ \t]*$))"
    + r"[^\n\[]*)"
    + "|"
    + _COMBINED.pattern
)

#: The leading handle inside a ``rawcite`` match — the part that resolves to
#: a cite key; the rest is the pasted citation text being superseded.
_RAWCITE_HANDLE = re.compile(r"(?:pa|pc|pk|pt)\d+(?:~\d+(?:\.\.\d+)?)?")

#: LaTeX special characters → their escaped forms (text mode). Applied to
#: plain prose only — never to math (``$…$``), code, or the markup we
#: emit ourselves.
_LATEX_SPECIALS = {
    "\\": r"\textbackslash{}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
}
_LATEX_SPECIALS_RE = re.compile("|".join(re.escape(k) for k in _LATEX_SPECIALS))

_MD_BOLD = re.compile(r"\*\*(.+?)\*\*")
#: Single-``*`` emphasis → ``\emph`` (parity with docx ``_SPAN`` / the web
#: reader). Applied AFTER bold, so a consumed ``**…**`` never reaches it; the
#: guard excludes ``**bold**``, ``a*b``, a spaced ``2 * 3`` multiplication,
#: an author-escaped ``\*`` (literal star) and the adsorbate star (``*NO``,
#: ``H*`` — ``utils/adsorbate_star``, gr674905).
_MD_ITALIC = re.compile(
    rf"(?<![*\w\\])\*(?!\s){adsorbate_star.STAR_NOT_FOLLOWED_BY_ELEMENT}"
    rf"([^*]+?)(?<![\s\\]){adsorbate_star.STAR_NOT_PRECEDED_BY_ELEMENT}\*(?!\w)"
)
_MD_CODE = re.compile(r"`([^`]+)`")
_HTML_SUB = re.compile(r"<sub>(.+?)</sub>")
_HTML_SUP = re.compile(r"<sup>(.+?)</sup>")
#: ``$$…$$`` (display) before ``$…$`` (inline); both stashed verbatim.
#: A ``\$`` is an author-escaped literal dollar, never a math delimiter —
#: pairing two of them (``Scaffold \$300 … staples \$200``) used to steal
#: the span as "math" and strand a bare ``$`` that opened math mode for the
#: rest of the document ("Missing $ inserted" far downstream). The body
#: admits escaped chars (``$a\$b$`` stays one span).
_MATH = re.compile(r"(?<!\\)\$\$.+?\$\$|(?<!\\)\$(?:\\.|[^$\\])+\$", re.DOTALL)


def _math_braces_balanced(span: str) -> bool:
    """True when a math span's unescaped ``{``/``}`` balance. Corpus text
    can carry garbled PDF-extracted math (e.g. seven ``\\sqrt{`` closed six
    times); passed through verbatim inside a ``\\footnote{…}`` the stray
    brace swallows the rest of the document ("Runaway argument … File ended
    while scanning \\@footnotetext") and kills the whole compile. Such a
    span is escaped as literal prose instead."""
    depth = 0
    escaped = False
    for ch in span:
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


#: Restrict the arithmetic exception to an operand-shaped body containing
#: an explicit binary operator. Parentheses alone also occur in numeric
#: currency prose (e.g. ``$10 (2025) $12 (2026)``). The operand-shaped ends
#: exclude ranges whose closing dollar cuts off the second operand.
_MATH_ARITHMETIC = re.compile(r"[+-]?[\d(][\d\s()+*/.-]*[\d)]")
_MATH_BINARY_OPERATOR = re.compile(r"[\d)]\s*[+*/-]\s*[+-]?[\d.(]")


def _math_plausible(span: str) -> bool:
    """Is a ``$…$`` candidate actually math — or a mispairing of two
    currency/stray dollars? LLM-authored prose mixes ``$10–50 per
    oligomer`` money-dollars with real math, and pairing two money-dollars
    swallows a half-sentence as "math" (nano-computer's DNA-linker chunk):
    the verbatim passthrough then emits live ``$``s that cascade into
    "Display math should end with $$" fatals downstream. A span that is
    long, or wordy without a single mathy character, is not math — its
    dollars fall through to the escaper and render as the literal ``$``
    the author meant. A numeric arithmetic span such as ``$(6 - 9)$``
    can bypass the whitespace heuristic when it has an explicit
    binary operator between operands."""
    body = span.strip("$")
    if len(body) > 120:
        return False
    if re.search(r"(?<!\\)\$", body):
        # A live $ INSIDE the body only happens when the $$…$$ display
        # alternation glues two stray author dollars around real spans
        # ($$2^30$ ($∼$$) — verbatim passthrough would emit an unpaired $.
        return False
    stripped = body.strip()
    if _MATH_ARITHMETIC.fullmatch(stripped) and _MATH_BINARY_OPERATOR.search(stripped):
        return True
    return not (body.count(" ") >= 2 and not re.search(r"[\\^_={}<>≈±×·]", body))


#: The complete set of ``\text<suffix>`` command names pylatexenc's OWN
#: character table can emit (``textdegree``, ``textmu`` is never one of
#: these — μ is ``\ensuremath{\mu}`` — but ``textonehalf`` is …), derived
#: from the table itself rather than hand-listed: this is what makes the
#: generic fallback in :func:`_math_encode_unicode` safe to apply — it
#: only ever rewrites a command *pylatexenc just emitted*, never an
#: author-written ``\textbf``/``\textit`` that happens to also start with
#: ``\text`` and appear (unusually) inside a math span.
_PYLATEXENC_TEXT_CMD_SUFFIXES = frozenset(
    m.group(1)
    for _v in get_builtin_uni2latex_dict().values()
    for m in re.finditer(r"\\text([A-Za-z]+)", _v)
)


def _unwrap_ensuremath(s: str) -> str:
    """Un-wrap every ``\\ensuremath{…}`` in *s*. pylatexenc emits this
    prose-mode wrapper ("switch into math mode for one symbol") for every
    glyph that already has a correct MATH command — Greek letters, ``≠``,
    ``≤``, ``±`` … — so inside a ``$…$`` span (already math mode) the
    wrapper is redundant; only its argument is wanted, re-wrapped in a
    plain ``{…}`` group so the unwrapped command can never merge with
    whatever text follows it (the same "Missing $\\Deltaδ$" mechanism
    :func:`_math_comment_safe` already guards for backslash-adjacent
    Unicode, generalised to backslash-adjacent ASCII too — a bare
    ``\\Delta`` immediately followed by ``x`` would otherwise parse as one
    undefined command ``\\Deltax``). Depth-aware, so it survives nested
    groups (``\\ensuremath{\\acute{\\ddot{\\upsilon}}}``) and repeats for
    every occurrence in *s*, not just the first."""
    out: list[str] = []
    i, n = 0, len(s)
    marker = "\\ensuremath{"
    while i < n:
        if not s.startswith(marker, i):
            out.append(s[i])
            i += 1
            continue
        depth = 1
        j = i + len(marker)
        while j < n and depth:
            if s[j] == "{":
                depth += 1
            elif s[j] == "}":
                depth -= 1
            j += 1
        out.append("{" + s[i + len(marker) : j - 1] + "}")
        i = j
    return "".join(out)


#: pylatexenc's remaining non-``\ensuremath`` translations for symbols
#: common in this corpus are PROSE-only commands — illegal (undefined
#: control sequence, or a mode error) inside ``$…$``. Each has a standard
#: MATH equivalent already available from the LaTeX kernel/``amsmath``
#: (both loaded by ``preamble.tex``; no new package). Every value is
#: brace-wrapped for the same anti-merge reason as ``_unwrap_ensuremath``.
#: ``\textdegree`` maps to bare ``\circ`` — the degree sign needs to be an
#: EXPONENT, not just present, so :data:`_MATH_DEGREE_CARET` inserts the
#: ``^`` a character earlier (``120°`` → ``120^°`` → ``120^{\circ}``;
#: ``90^°`` — the author already wrote the caret — is left alone).
_MATH_TEXT_TO_MATH_CMD = {
    r"\textdegree": r"{\circ}",
    r"\textrightarrow": r"{\rightarrow}",
    r"\texttimes": r"{\times}",
    r"\textperiodcentered": r"{\cdot}",
}
_MATH_DEGREE_CARET = re.compile(r"(?<!\^)°")

#: pylatexenc's *accent* macros for precomposed Latin letters (Å →
#: ``\r{A}``, é → ``\'e`` …) are equally prose-only. Every classic LaTeX
#: accent name has a same-argument MATH accent (kernel, no package) — a
#: mechanical command-name swap, not a new character table. ``r``/``v``
#: are the only letter-named accents (ring, caron) with a clean math
#: equivalent; the rest (cedilla, breve, tie, dot-under, bar-under,
#: Hungarian umlaut) have none and fall to the generic ``\text{…}``
#: fallback below rather than an undefined-in-math command.
_MATH_ACCENT_CMD = {
    "'": "acute", "`": "grave", "^": "hat", "~": "tilde",
    '"': "ddot", "=": "bar", ".": "dot", "r": "mathring", "v": "check",
}  # fmt: skip
#: Symbol-named accents (``\'a``, optionally brace-protected as pylatexenc
#: emits for the dotless-i forms, ``{\'\i}``) — argument is the very next
#: token, ``\i``/``\j`` (dotless i/j) or a single character.
_MATH_SYMBOL_ACCENT_RE = re.compile(r"\{?\\([`'^~\"=.])(\\[ij]|[^\\{}])\}?")
#: Letter-named accents (``\r{A}``, ``\c{c}`` …) — always brace-delimited.
_MATH_LETTER_ACCENT_RE = re.compile(r"\\([rcuvHtdb])\{([^{}]*)\}")
#: ``\i``/``\j`` (text-mode dotless i/j) inside a math accent argument
#: must be the MATH dotless forms instead — ``\imath``/``\jmath``.
_MATH_DOTLESS = {"\\i": "\\imath", "\\j": "\\jmath"}


def _mathify_accent(m: re.Match[str]) -> str:
    letter, arg = m.group(1), m.group(2)
    math_accent = _MATH_ACCENT_CMD.get(letter)
    if math_accent is None:
        # No clean math accent (cedilla, breve, Hungarian umlaut, tie,
        # dot-/bar-under) — \text{…} beats an undefined-in-math command.
        return f"\\text{{{m.group(0)}}}"
    return f"\\{math_accent}{{{_MATH_DOTLESS.get(arg, arg)}}}"


_MATH_TEXT_CMD_RE = re.compile(r"\\text([A-Za-z]+)")


def _math_text_fallback(m: re.Match[str]) -> str:
    """Any other pylatexenc-emitted ``\\text<suffix>`` command with no math
    equivalent above (``\\textonehalf``, ``\\textcelsius`` …) — genuinely
    unknown suffixes (i.e. this isn't pylatexenc's output at all, most
    likely author-written ``\\textbf``/``\\textit`` inside a math span)
    are left completely alone."""
    if m.group(1) not in _PYLATEXENC_TEXT_CMD_SUFFIXES:
        return m.group(0)
    return f"\\text{{{m.group(0)}}}"


def _math_encode_unicode(span: str) -> str:
    """Translate non-ASCII characters inside a verbatim math span to
    MATH-mode LaTeX commands — the math-context analogue of
    :func:`_encode_unicode`, which never runs on math content (stashed
    verbatim past it — see :func:`_render_gap`). This is *why* prod's
    38k+ chunks with a Unicode character inside ``$…$`` degrade: LuaLaTeX
    hits ``≠``/``°``/``α``… raw against a math font table with no such
    glyph ("Missing character").

    Reuses the prose conversion table. Unmapped glyphs stay verbatim. No hand-written character
    table: coverage is exactly ``_U2L``'s. What's hand-written here is
    small and closed — pylatexenc's PROSE-mode *output forms* (a
    ``\\ensuremath{…}`` wrapper, a couple of bare prose commands, a
    handful of named accent commands) adapted to their MATH-mode
    equivalents, which is a different problem than character coverage.
    Left deliberately unmapped: Unicode sub/superscript digits (``⁻``,
    ``₂`` …, handled in prose by ``_normalize_subsup``) and CJK — both
    already-existing prose-only escape hatches (``\\textsuperscript``,
    ``\\cjktext``) whose behaviour inside math mode is unverified; neither
    was in the diagnosis's required scope."""
    span = _MATH_DEGREE_CARET.sub("^°", span)
    encoded = normalize("NFC", span).translate(_UNICODE_TEX)
    encoded = _unwrap_ensuremath(encoded)
    for cmd, math_cmd in _MATH_TEXT_TO_MATH_CMD.items():
        encoded = encoded.replace("{" + cmd + "}", math_cmd).replace(cmd, math_cmd)
    encoded = _MATH_SYMBOL_ACCENT_RE.sub(_mathify_accent, encoded)
    encoded = _MATH_LETTER_ACCENT_RE.sub(_mathify_accent, encoded)
    return _MATH_TEXT_CMD_RE.sub(_math_text_fallback, encoded)


def _math_comment_safe(span: str) -> str:
    """Escape unescaped ``%`` and ``#`` inside a verbatim math span. A raw
    ``%`` starts a LaTeX comment mid-math — it eats the closing ``$`` and the
    rest of the source line ("Missing $ inserted" on the next line; prod
    chunk 1507177's ``CV $<20%$``) — and a raw ``#`` is a macro-parameter
    error. ``\\%``/``\\#`` render as the literal glyphs, preserving intent.

    Also splits a ``\\command`` from an immediately following non-ASCII
    letter: under LuaTeX Unicode letters are catcode-letter, so
    ``$\\Deltaδ$`` parses as ONE undefined control sequence (fatal;
    nano-computer's ``$\\Deltaδ ≈0.5$``). ``\\Delta{}δ`` is what the
    author meant and renders identically.

    A raw ``&`` outside an alignment environment is equally fatal
    ("Misplaced alignment tab"; nano-computer's pseudocode
    ``$f = `faceID` & `0b11`$``) — escaped unless the span carries a real
    ``\\begin{matrix/align/…}`` where ``&`` is structural.

    Also runs :func:`_math_encode_unicode` — the math-mode analogue of
    the Unicode→LaTeX translation prose gets from :func:`_encode_unicode`,
    which this verbatim path otherwise never reaches (gr339 blast radius:
    38k+ live chunks with a Unicode char inside ``$…$``, silently dropped
    or mis-rendered by LuaLaTeX's math font). Runs AFTER the backslash
    split above (which needs to see the original Unicode letters to
    detect the ``\\cmd``-adjacency it guards)."""
    span = re.sub(r"(\\[A-Za-z]+)(?=[^\x00-\x7f])", r"\1{}", span)
    span = _math_encode_unicode(span)
    if "\\begin" not in span:
        span = re.sub(r"(?<!\\)&", r"\\&", span)
    return re.sub(r"(?<!\\)([%#])", r"\\\1", span)


def lint_math_spans(text: str) -> list[str]:
    """Advisory complaints about the ``$…$`` spans in ``text`` that this
    exporter would DEMOTE to escaped literal prose rather than render as
    math, plus any stray unpaired ``$``. Shared with the draft write-path
    lint (``draft/lint.math_form_hint``) so an authoring agent
    hears about a broken span in the ``put``/``edit`` response instead of
    from a failed export hours later — and so the lint and the exporter's
    own demotion predicates (:func:`_math_braces_balanced`,
    :func:`_math_plausible`) can never disagree. One complaint per
    distinct offending span; empty when clean."""
    out: list[str] = []
    seen: set[str] = set()
    for m in _MATH.finditer(text):
        span = m.group(0)
        if span in seen:
            continue
        seen.add(span)
        shown = span if len(span) <= 60 else span[:57] + "…"
        if not _math_braces_balanced(span):
            out.append(
                f"`{shown}` — unbalanced {{ }} braces; exports as escaped "
                "literal text, not math"
            )
        elif not _math_plausible(span):
            out.append(
                f"`{shown}` — reads as prose/currency accidentally paired "
                "between two $s, not math; exports literally (escape money "
                "as \\$, or fix the formula)"
            )
    # Paired spans are consumed above — any unescaped $ left over is a
    # stray half of a pair (opens math mode for the rest of the document
    # if it ever reaches TeX raw).
    if re.search(r"(?<!\\)\$", _MATH.sub("", text)):
        out.append("a stray unpaired `$` — escape currency/literals as \\$")
    return out


#: A paragraph chunk whose ENTIRE (stripped) text is one ``$$…$$`` span is
#: "a display equation", not just math *inside* a paragraph — the shape
#: :func:`_standalone_equation` numbers. An optional ``*`` immediately
#: after the closing ``$$`` is the author's escape hatch (mirrors LaTeX's
#: own ``equation``/``equation*`` convention): it is stripped and the span
#: renders through the ordinary math path, unnumbered.
_STANDALONE_EQ = re.compile(
    r"\A\$\$(?P<body>(?:(?!\$\$).)+)\$\$(?P<star>\*)?\Z", re.DOTALL
)


def _standalone_equation(text: str | None) -> tuple[str, bool] | None:
    """``(math_body, starred)`` when ``text`` (a chunk's full text) is
    exactly one ``$$…$$`` span, optionally star-suffixed, and nothing
    else. ``None`` for anything else (mixed prose, an empty/unbalanced
    body) — that falls through to the ordinary inline render, byte-
    identical to before this feature existed. Shared by both exporters
    (``export/docx.py`` imports this) so they number identically."""
    if not text:
        return None
    m = _STANDALONE_EQ.match(text.strip())
    if m is None:
        return None
    body = m.group("body")
    if not body.strip() or not _math_braces_balanced(body):
        return None
    return body, bool(m.group("star"))


def _render_equation(body: str, dc: str) -> list[str]:
    """A standalone display equation → a numbered LaTeX ``equation``
    environment, labeled ``chunk:<dc>`` *inside* the environment — so
    cleveref records the label's type as ``equation`` (a label placed
    after ``\\end{equation}`` would instead inherit whatever counter was
    last stepped, not necessarily this one). An existing ``[dc<id>]``
    cross-ref elsewhere then resolves through the unchanged
    :func:`_draft_xref` path to "Eq. (N)", no new authoring syntax."""
    return [
        "\\begin{equation}",
        f"\\label{{chunk:{dc}}}",
        _math_comment_safe(body.strip()),
        "\\end{equation}",
    ]


# ── shared draft-text normalisation (both exporters) ──────────────────
# Drafts may carry verbatim LaTeX a precis author wouldn't write — most
# often when an LLM drafts in LaTeX rather than precis markup. These two
# fixes run BEFORE the reference/prose walk so both exporters (this one and
# ``export/docx``) treat the input identically and never drift.

#: ``\cite{a,b}`` / ``\citep[p.5]{a}`` / ``\citet*{a}`` — LaTeX citation
#: commands. Folded to the explicit ``[§key]`` bracket form, which the
#: grammar already resolves (for any key length, unlike a bare key — the
#: bare-cite pattern needs ≥3 surname letters to stay off prose). So each
#: key becomes a single resolved ``\cite{key}`` / ``[n]`` mark instead of
#: leaking its ``\cite{…}`` wrapper as literal escaped text.
_LATEX_CITE = re.compile(r"\\cite[a-z]*\*?(?:\[[^\]]*\])*\{([^}]*)\}")

#: A ``$…$`` whose body starts with ``_`` or ``^`` has an EMPTY base — the
#: author put the base outside the math (chemistry style: ``Zr$_6$``,
#: ``UO$_2^{2+}$``). That renders as a floating subscript in LaTeX and an
#: empty-box placeholder (``<m:e/>``) in Word. Pull the adjacent preceding
#: token into the math so the base is non-empty (``Zr$_6$`` →
#: ``$\mathrm{Zr}_6$``), upright — an element symbol is not a variable.
#: The token may sit right after a closing ``$`` (``$W_{18}$O$_{49}$`` → the
#: ``O`` base), so the lookbehind only forbids a word char, not ``$``.
_EMPTY_BASE_MATH = re.compile(r"(?<!\w)([A-Za-z0-9)\]]+)\$([_^][^$]+)\$")

#: ``$sp^2$`` / ``$sp^3$`` — hybridisation labels written as math set
#: ``sp`` in italic, as if a product of two variables. Upright is the
#: chemistry convention (``$\mathrm{sp}^3$``); the exponent is kept as is.
_SP_HYBRID_MATH = re.compile(r"\$sp\^(\{?[23]\}?)\$")


def _fold_cite(m: re.Match[str]) -> str:
    keys = [k.strip() for k in m.group(1).split(",") if k.strip()]
    return "".join(f"[§{k}]" for k in keys)


def preprocess_draft_inline(text: str) -> str:
    """Normalise a chunk's raw text before the reference/prose walk: fold
    LaTeX ``\\cite`` commands to ``[§key]`` citations, and repair empty-base
    ``$…$`` math (see ``_LATEX_CITE`` / ``_EMPTY_BASE_MATH``). Shared by both
    the LaTeX and docx exporters so they handle verbatim LaTeX identically."""
    text = _LATEX_CITE.sub(_fold_cite, text)
    text = _EMPTY_BASE_MATH.sub(r"$\\mathrm{\1}\2$", text)
    text = _SP_HYBRID_MATH.sub(r"$\\mathrm{sp}^\1$", text)
    return text


@dataclass
class RenderResult:
    """The assembled body plus what it referenced."""

    body: str
    supplement: list[Any] = field(default_factory=list)
    title_tex: str | None = None
    cited_slugs: list[str] = field(default_factory=list)
    acronyms: dict[str, str] = field(default_factory=dict)  # short → long
    acronym_keys: dict[str, str] = field(default_factory=dict)  # short → gls key
    warnings: list[str] = field(default_factory=list)
    #: figure assets to materialise beside main.tex — (relpath, bytes). The figure medium axis
    #: slice 4: raster blobs pass through, SVG/canvas figures rasterise to PNG.
    figures: list[tuple[str, bytes]] = field(default_factory=list)
    #: the render pass's :class:`~precis.export._trust_marks.TrustTracker`
    #: (``None`` when the render had no store) — carries the accumulated
    #: end-matter marks + override record for :func:`export_draft`.
    trust: Any = None
    #: figures whose ``meta["figure"]["data_package"]`` snapshot was present
    #: (draft-pathway-figures-data-package.md) — collected in reading order,
    #: one entry per such figure. Empty when the draft has none.
    data_package: list[DataPackageFigure] = field(default_factory=list)
    #: finding ref id -> cite keys that finding's cite sites emitted in the
    #: body (see :attr:`_Ctx.claim_cites`).
    claim_cites: dict[int, list[str]] = field(default_factory=dict)
    #: the draft carries an author-written "AI contributions" heading
    #: (:func:`walker.has_ai_contributions`) — the export uses it as
    #: written instead of generating the section (gr725421).
    has_ai_contributions: bool = False


@dataclass
class ExportResult:
    """Paths written + diagnostics."""

    main_tex: Path
    bib: Path
    preamble: Path
    latexmkrc: Path
    cited_slugs: list[str]
    acronyms: dict[str, str]
    warnings: list[str]
    #: Set only when ``export_draft(include_sources=True)`` — the resolved
    #: cited-source bundle whose present PDFs were copied into ``sources/``
    #: and appended as a ``pdfpages`` appendix. ``None`` otherwise.
    source_bundle: Any | None = None
    #: Set only when the draft rendered ≥1 figure carrying a data-package
    #: snapshot — the ``data-package.json`` sidecar written beside
    #: ``main.tex`` (draft-pathway-figures-data-package.md). ``None`` when
    #: no figure carried a snapshot, so a snapshot-free export is
    #: byte-identical to before.
    data_package_path: Path | None = None
    #: ``doc_type='poster'`` exports only — the resolved branding profile
    #: written into the build dir (``poster_profile.json``; the poster
    #: path also reports it as :attr:`preamble`). ``None`` otherwise.
    poster_profile: Path | None = None


def _latex_escape(text: str) -> str:
    """Escape LaTeX specials in a run of plain prose."""
    return _LATEX_SPECIALS_RE.sub(lambda m: _LATEX_SPECIALS[m.group(0)], text)


def _acronym_key(short: str) -> str:
    """A bare ``\\newacronym`` key from an abbreviation's short form.

    Lowercased, non-alphanumerics dropped, ``a`` prefix guards a
    digit-leading short (``3d`` → ``a3d``) so the key is a valid LaTeX
    control-sequence argument. Collisions are resolved later by
    :func:`_acronym_keymap`, which owns the final short→key mapping."""
    key = re.sub(r"[^a-z0-9]", "", short.lower())
    if not key:
        key = "x"
    if key[0].isdigit():
        key = "a" + key
    return key


def _acronym_keymap(abbrevs: dict[str, str]) -> dict[str, str]:
    """Deterministic ``{short: glossary-key}`` map with **collision
    resolution** — two distinct shorts that sanitise to the same key
    (``PEI`` and ``P.E.I.`` → ``pei``) would otherwise emit a duplicate
    ``\\newacronym`` and a fatal LaTeX error. Sorted iteration + numeric
    suffix on collision keeps the mapping stable across runs."""
    out: dict[str, str] = {}
    used: set[str] = set()
    for short in sorted(abbrevs):
        base = _acronym_key(short)
        key = base
        n = 2
        while key in used:
            key = f"{base}{n}"
            n += 1
        used.add(key)
        out[short] = key
    return out


#: Unicode subscript / superscript digits, signs and letters → the literal chars
#: they stand for. pylatexenc has no mapping for these (it would ``keep``
#: them verbatim, and a literal ``₂`` is a hard ``inputenc`` error under
#: pdflatex — the MoS₂ / CO₂ class), so we transliterate runs of them to
#: ``\textsubscript{…}`` / ``\textsuperscript{…}`` *before* pylatexenc.
_SUBSCRIPT: dict[int, str] = {0x2080 + i: str(i) for i in range(10)}
_SUBSCRIPT.update({0x208A: "+", 0x208B: "-", 0x208C: "=", 0x208D: "(", 0x208E: ")"})
_SUBSCRIPT.update({0x2090 + i: letter for i, letter in enumerate("aeoxəhklmnpst")})
_SUPERSCRIPT: dict[int, str] = {0x2070: "0", 0x00B9: "1", 0x00B2: "2", 0x00B3: "3"}
_SUPERSCRIPT.update({0x2074 + i: str(i + 4) for i in range(6)})  # ⁴..⁹
_SUPERSCRIPT.update(
    {0x207A: "+", 0x207B: "-", 0x207C: "=", 0x207D: "(", 0x207E: ")", 0x207F: "n"}
)
_SUB_RUN = re.compile("[" + "".join(map(chr, _SUBSCRIPT)) + "]+")
_SUP_RUN = re.compile("[" + "".join(map(chr, _SUPERSCRIPT)) + "]+")


def _normalize_subsup(s: str) -> str:
    """Collapse runs of Unicode sub/superscript characters into a single
    ``\\textsubscript{…}`` / ``\\textsuperscript{…}`` (so ``MoS₂`` →
    ``MoS\\textsubscript{2}`` and ``10⁻³`` → ``10\\textsuperscript{-3}``).
    Runs into one command so ``₁₀`` is one subscript, not two boxes.
    Runs on already-LaTeX-escaped text — the braces it introduces are
    real LaTeX grouping, deliberately not re-escaped."""
    s = _SUB_RUN.sub(
        lambda m: (
            r"\textsubscript{" + "".join(_SUBSCRIPT[ord(c)] for c in m.group(0)) + "}"
        ),
        s,
    )
    return _SUP_RUN.sub(
        lambda m: (
            r"\textsuperscript{"
            + "".join(_SUPERSCRIPT[ord(c)] for c in m.group(0))
            + "}"
        ),
        s,
    )


#: Unicode ranges that need a CJK-capable font — Latin Modern has none, so a
#: bare CJK glyph renders as a missing-glyph rule under lualatex. pylatexenc
#: has no LaTeX-command mapping for these (``keep`` passes them through), so we
#: wrap contiguous runs in ``\cjktext{…}`` (a preamble macro backed by a CJK
#: font, identity when none is installed) *after* pylatexenc runs.
_CJK_RUN = re.compile(
    "["
    "\u3000-\u303f"  # CJK symbols & punctuation
    "\u3040-\u30ff"  # Hiragana + Katakana
    "\u3400-\u4dbf"  # CJK Extension A
    "\u4e00-\u9fff"  # CJK Unified Ideographs
    "\uf900-\ufaff"  # CJK Compatibility Ideographs
    "\uff00-\uffef"  # Halfwidth & Fullwidth Forms
    "\uac00-\ud7af"  # Hangul syllables
    "]+"
)


def lint_export_glyphs(
    text: str, chunk: str, seen: set[str], warnings: list[str]
) -> None:
    """Report each unsupported glyph once, at its first source in this export."""
    for ch in dict.fromkeys(normalize("NFC", text)):
        code = ord(ch)
        if (
            ch in seen
            or code in _UNICODE_TEX
            or code in _SUBSCRIPT
            or code in _SUPERSCRIPT
            or any(lo <= code <= hi for lo, hi in ALLOWED_RANGES)
            or _CJK_RUN.fullmatch(ch)
        ):
            continue
        seen.add(ch)
        warnings.append(f'glyph U+{code:04X} "{ch}" in {chunk}')


def _wrap_cjk(s: str) -> str:
    """Wrap contiguous CJK runs in ``\\cjktext{…}`` so the preamble's CJK font
    renders them. Runs on already-encoded LaTeX; the braces it adds are real
    grouping. A no-op when there is no CJK."""
    return _CJK_RUN.sub(lambda m: f"\\cjktext{{{m.group(0)}}}", s)


def _encode_unicode(escaped: str) -> str:
    """Translate non-ASCII characters to LaTeX commands (``≈`` →
    ``\\approx``, ``α`` → ``\\alpha``), leaving ASCII (incl. backslash
    escapes just emitted) untouched (``non_ascii_only``). Sub/superscript
    characters are transliterated first (pylatexenc has no mapping and would
    pass them through verbatim). CJK runs (also kept verbatim by
    pylatexenc) are wrapped in ``\\cjktext{…}`` for CJK-font rendering
    instead of a missing-glyph rule — the single biggest determinism
    lever against a "missing character" on arbitrary scientific prose.
    Unknown glyphs stay verbatim — under lualatex that's a recoverable
    warning, not a fatal error (the compile-repair loop is the
    backstop)."""
    return _wrap_cjk(
        _normalize_subsup(normalize("NFC", escaped)).translate(_UNICODE_TEX)
    )


def _glsify(
    text: str, ctx: _Ctx, preceding: str | None, stash: Callable[[str], str]
) -> str:
    """Abbreviations in *raw* prose → stashed glossary calls; the matching
    (which occurrence defines, what is left alone) is the docx exporter's,
    :func:`precis.export._abbrev.expand`. Runs before escaping, so a short
    or long form with a LaTeX special in it matches like any other.

    ``ctx.seen_acr`` threads the defined shorts across the whole render
    (document order == glossaries' first-use order). The first use is
    plain ``\\gls``/``\\glspl`` (``\\Gls`` at a sentence start); every later
    use is ``\\glstip``/``\\glspltip`` — the bare short wrapped in a
    non-printing ``\\pdftooltip`` revealing the full term on hover. Only
    later uses are wrapped since a pdftooltip box can't break across a
    line and the first-use expansion is multi-word. A heading's use is
    ``\\glsfmtshort`` (robust, bookmark-safe, does not count as the first
    use)."""
    if not ctx.keymap:
        return text
    # Only a short with a glossary key can become a \gls call.
    abbrevs = {s: ctx.abbrevs.get(s, "") for s in ctx.keymap if s}
    out: list[str] = []
    renderer = LatexRenderer(ctx)
    for seg in walker.term_segments(
        text, abbrevs, ctx.seen_acr, preceding=preceding, heading=ctx.in_heading
    ):
        if isinstance(seg, str):
            out.append(seg)
            continue
        tex: list[str] = []
        renderer.term(tex, seg)
        out.append(stash("".join(tex)))
    return "".join(out)


def _heading_glsadd(ctx: _Ctx) -> str:
    """``\\glsadd`` for the shorts the last heading printed bare, emitted
    after the heading (not inside the moving argument): ``\\glsfmtshort``
    does not index, and the acronym list should carry every short the
    reader sees, as the docx list does."""
    adds = "".join(f"\\glsadd{{{k}}}" for k in ctx.heading_keys)
    ctx.heading_keys.clear()
    return adds


def _gls_use(use: _abbrev.Use, keymap: dict[str, str]) -> str:
    """One :class:`~precis.export._abbrev.Use` as a glossary call."""
    key, pl = keymap[use.short], "pl" if use.plural else ""
    if use.prefix:
        # ``word-SHORT``: the word is literal text, the short defines itself
        # after the compound (the long form cannot replace it mid-word).
        head = _encode_unicode(_latex_escape(use.prefix)) + "-"
        if use.mode == "first":
            o, c = ("{[}", "{]}") if use.bracket else ("(", ")")
            return (
                f"{head}\\glsxtrshort{pl}{{{key}}} "
                f"{o}\\glsxtrlong{pl}{{{key}}}{c}"
                f"\\glsadd{{{key}}}\\glsunset{{{key}}}"
            )
        use = replace(use, prefix="")
        return head + _gls_use(use, keymap)
    if use.mode == "bare":
        return f"\\glsfmtshort{pl}{{{key}}}"
    if use.mode == "later":
        return f"\\gls{pl}tip{{{key}}}"
    if use.mode == "unset":
        return f"\\glsunset{{{key}}}\\gls{pl}{{{key}}}"
    if use.pair is not None:
        sep, kb = _encode_unicode(_latex_escape(use.pair[0])), keymap[use.pair[1]]
        o, c = ("{[}", "{]}") if use.bracket else ("(", ")")
        long = "Glsxtrlong" if use.capital else "glsxtrlong"
        return (
            f"\\{long}{{{key}}}{sep}\\glsxtrlong{{{kb}}} "
            f"{o}\\glsxtrshort{{{key}}}{sep}\\glsxtrshort{{{kb}}}{c}"
            f"\\glsunset{{{key}}}\\glsunset{{{kb}}}"
        )
    cmd = ("G" if use.capital else "g") + "ls" + pl
    return f"\\glsbrk{{\\{cmd}}}{{{key}}}" if use.bracket else f"\\{cmd}{{{key}}}"


@dataclass
class _Ctx:
    """Per-export render state threaded through the inline pass."""

    keymap: dict[str, str]  # abbreviation short → glossary key
    known_handles: set[str]  # every live dc<id> chunk handle in the draft
    # store stays Any: unit tests construct _Ctx directly with hand-rolled
    # fakes (_PaperStore/_FindingStore/types.SimpleNamespace) narrower than
    # the Store render_body/build_bib need — to resolve a paper handle
    # (pc/pa) → cite_key
    store: Any = None
    audience: Any = None
    moving_arg: bool = False
    supplement_notes: list[str] = field(default_factory=list)
    legacy_to_dc: dict[str, str] = field(default_factory=dict)  # ¶base58 → dc
    cited: list[str] = field(default_factory=list)
    #: finding ref id -> cite keys its cite sites emitted (only keys already
    #: in ``cited``; recording never registers one), for the
    #: published-claims section's "Sources".
    claim_cites: dict[int, list[str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    warned_glyphs: set[str] = field(default_factory=set)
    #: Read cache for the pin lint (:func:`precis.nanopub.pin_lint.warn_export`).
    pin_ctx: Any = None
    seen_acr: set[str] = field(default_factory=set)  # shorts already defined
    #: Rendering a heading / block title: abbreviations print as the bare
    #: ``\\glsfmtshort`` and are not defined there (gr491599 M2).
    in_heading: bool = False
    #: glossary keys the heading being rendered printed bare, for
    #: :func:`_heading_glsadd`.
    heading_keys: list[str] = field(default_factory=list)
    abbrevs: dict[str, str] = field(default_factory=dict)  # short → long form
    #: Set by :func:`_render_finding_cite` when a cite mark was dropped for
    #: want of any citable source; :func:`_render_inline` reads and clears it
    #: to pull the preceding space off the dropped mark.
    dropped_cite: bool = False
    figures: list[tuple[str, bytes]] = field(default_factory=list)  # (relpath, bytes)
    data_package: list[DataPackageFigure] = field(default_factory=list)
    doc_type: str = ""  # meta.workspace.doc_type; "patent" → in-text cites, no bib
    footnote_refs: bool = (
        False  # reMarkable mode: source cites → self-contained footnotes
    )
    #: Link each in-text ``[n]`` to ``https://doi.org/<doi>`` (normal mode
    #: only — patent/footnote modes have their own citation rendering and are
    #: unaffected). The link rides on the bib entry (``userb``) and the
    #: preamble's :data:`_CITE_LINK_PREAMBLE`, so no text is added to the
    #: body. ``--no-doi-links`` / ``params.doi_links=False`` turns it off,
    #: independently of ``library_links``.
    doi_links: bool = True
    #: Link ``[n]`` to the library discovery search
    #: (:attr:`precis.config.PrecisConfig.library_label`) when the paper has
    #: no DOI link, and print that link in the bibliography entry.
    #: ``--no-library-links`` / ``params.library_links=False`` turns it off,
    #: independently of ``doi_links``.
    library_links: bool = True
    #: Link text of the bibliography's library-search link
    #: (:attr:`precis.config.PrecisConfig.library_label`). Read from config
    #: ONCE by :func:`render_body` and threaded through here; an empty string
    #: (the dataclass default, used by tests that construct ``_Ctx``
    #: directly) falls back to :func:`~precis.config.load_config` in
    #: ``__post_init__``.
    library_label: str = ""
    #: Search-URL template for the library link
    #: (:attr:`precis.config.PrecisConfig.library_search_url`) — same
    #: once-per-export loading and test-fallback rule as
    #: :attr:`library_label`.
    library_search_url: str = ""
    #: ``{ref_id: (target_ref, is_si)}`` memo for
    #: :func:`precis.store.si_links.cite_target_for`, and ``{slug: (slug,
    #: is_si)}`` memo for :func:`_resolve_si_slug`.
    _cite_target_cache: dict[int, tuple[Any, bool]] = field(
        default_factory=dict, repr=False
    )
    _si_slug_cache: dict[str, tuple[str, bool]] = field(
        default_factory=dict, repr=False
    )
    #: Parent slugs that were cited from a supplementary-information record
    #: (the cite site renders ``\cite[SI]{parent}``), in first-cited order.
    si_cited: list[str] = field(default_factory=list)
    #: Cite marks emitted so far; the ``\x01<i>\x01`` sentinel after each
    #: ``\cite`` names its entry, so :func:`_merge_adjacent_cites` can hand
    #: the walker resolved groups. Equal marks share one index, so a repeated
    #: mark renders to an identical string (:class:`walker.RepeatGuard`).
    #: Print every repeated cite mark (:class:`walker.RepeatMarks` drops a
    #: mark equal to the previous printed one of its block).
    repeat_cites: bool = False
    #: Two records of one DOI cite one bib key (set in ``__post_init__``).
    doi_aliases: walker.DoiAliases = field(init=False, repr=False)
    _cite_marks: list[walker.CiteGroup] = field(default_factory=list, repr=False)
    #: The plain text before and after each cite occurrence
    #: (:func:`walker.mark_context`); the ``\x06<i>\x06`` tag after a
    #: sentinel names its entry.
    _cite_contexts: list[tuple[str, str]] = field(default_factory=list, repr=False)
    _cite_mark_ids: dict[walker.CiteGroup, int] = field(
        default_factory=dict, repr=False
    )
    #: Trust-mark bookkeeping (the trust-surfaces export marking) — set in
    #: ``__post_init__`` from ``store`` so every existing call site that
    #: only ever passed ``store=`` keeps working unchanged.
    trust: Any = None
    #: ``dc`` handles of uncleared third-party figures the caller waived
    #: under ``placeholder_figures``: rendered as a withheld box, the image
    #: is never loaded or embedded.
    withheld_figures: frozenset[str] = frozenset()
    #: ``dc`` handles of heading chunks that render as unnumbered
    #: ``\\paragraph`` — cross-referenced with ``\\nameref``, not ``\\cref``.
    paragraph_handles: frozenset[str] = frozenset()
    #: The numbering pre-pass and the chunk being rendered: only used to
    #: tell a reference into the citing chunk's own section
    #: (:func:`walker.relative_word`; cleveref still numbers the rest).
    xref_pass: walker.XrefNumbers | None = None
    #: ``dc`` handles of cross-ref targets that resolve to a numbered
    #: section: :func:`_polish_xrefs` appends ``(\cpageref{…})`` to their
    #: ``\cref`` mark, so the reader finds the section by page (gr690475).
    page_xrefs: set[str] = field(default_factory=set)
    cursor: walker.XrefCursor = field(default_factory=walker.XrefCursor)
    retraction_marks: RetractionMarks = field(default_factory=RetractionMarks)
    #: Memo for :func:`walker.dead_xref` — a dead cross-ref handle maps to
    #: ``(replacement dc | None, neutral text)`` (gr493181).
    _dead_xref_cache: dict[str, tuple[str | None, str]] = field(
        default_factory=dict, repr=False
    )
    #: ``doc_type='poster'`` render mode: heading chunks inside a block
    #: render as bold run-in lines (block titles are the real headings),
    #: and figure/table chunks emit non-floating markup — ``figure``
    #: floats and ``longtable`` both error inside the template's
    #: stretch-minipage columns.
    poster: bool = False

    def __post_init__(self) -> None:
        self.doi_aliases = walker.DoiAliases(self.store, self.cited, self.warnings)
        if self.trust is None and self.store is not None:
            from precis.export._trust_marks import TrustTracker

            self.trust = TrustTracker(self.store)
        if not self.library_label or not self.library_search_url:
            from precis.config import load_config

            cfg = load_config()
            self.library_label = self.library_label or cfg.library_label
            self.library_search_url = self.library_search_url or cfg.library_search_url

    @property
    def patent_mode(self) -> bool:
        return self.doc_type == _PATENT_DOC_TYPE


#: A bare (unbracketed) internal handle token in prose — two-letter kind
#: code + a 4+-digit id, not inside a URL/DOI/path (no ``/``, ``.``, ``:``,
#: ``~``, ``-`` right before it) and no ``~``-selector or numeric-fraction
#: continuation after. Same shape as the docx exporter's: the 4-digit
#: floor keeps chemistry (``co2``, ``pt111``) literal and
#: :func:`_bare_handle_tex`'s registry check does the rest.
_BARE_HANDLE = re.compile(r"(?<![\w/.:~-])[a-z]{2}\d{4,}(?![\w~]|[-.]\d)")

#: Kinds whose bare handle token dispatches as a citation — the same set
#: ``_render_target`` routes to a cite dispatch rather than a record link.
_BARE_CITE_KINDS = frozenset({"paper", "patent", "finding"})


def _bare_handle_tex(m: re.Match[str], ctx: _Ctx, stash: Callable[[str], str]) -> str:
    """A bare handle token in prose → its render, for :data:`_BARE_HANDLE`.

    The web reader autolinks ``pa57151`` (gripe 553317); a bare token here
    takes the same dispatch the bracketed ``[pa5]`` form uses — cite kinds
    cite, a ``dc`` chunk cross-refs, an audience-aware record links. A
    cite-kind token that resolves to nothing stays literal (a bare token
    must never silently vanish); any other unrendered record splices its
    title, the docx exporter's treatment (gr493181)."""
    token = m.group(0)
    parsed = handle_registry.parse(token)
    if parsed is None:
        return token
    rendered = _render_target(token, None, ctx)
    if rendered:
        return stash(rendered)
    if parsed[0] in _BARE_CITE_KINDS:
        return token
    title = _neutralise(record_title(token, ctx.store))
    if title == parsed[0]:  # fell back to the kind name — worth a warning
        ctx.warnings.append(f"bare handle {token!r} in prose rendered as {parsed[0]!r}")
    return title


def _render_gap(
    text: str, ctx: _Ctx, *, preceding: str | None = None, source: str = "export text"
) -> str:
    """Render a non-reference run of prose to LaTeX: math + code stashed
    verbatim, sub/sup → ``\\textsubscript`` / ``\\textsuperscript``,
    ``**bold**`` → ``\\textbf``, ``\\gls`` for known abbreviations,
    non-ASCII → LaTeX commands, the rest LaTeX-escaped. ``preceding`` is
    the chunk's source text before this run (``""`` at the chunk start,
    ``None`` unknown), for :func:`_glsify`'s sentence and parenthesis
    context."""
    if not text:
        return ""
    lint_export_glyphs(text, source, ctx.warned_glyphs, ctx.warnings)
    stash: list[str] = []

    def _stash(rendered: str) -> str:
        stash.append(rendered)
        return f"\x00{len(stash) - 1}\x00"

    # 1. Math verbatim (keeps _ ^ \ and unicode intact for KaTeX/LaTeX).
    #    Brace-unbalanced spans fall through to step 4's escaping — literal
    #    text beats a runaway argument (see _math_braces_balanced) — and a
    #    passed-through span gets its raw %/# escaped (_math_comment_safe).
    def render_math(match: re.Match[str]) -> str:
        span = match.group(0)
        if not _math_braces_balanced(span):
            warning = f"unbalanced math braces in {source}; rendered as prose"
            if warning not in ctx.warnings:
                ctx.warnings.append(warning)
            return span
        return _stash(_math_comment_safe(span)) if _math_plausible(span) else span

    s = _MATH.sub(render_math, text)
    # 2. Inline code → \texttt with its content escaped.
    s = _MD_CODE.sub(lambda m: _stash(f"\\texttt{{{_latex_escape(m.group(1))}}}"), s)
    # 2b. An author-escaped ``\$`` means a literal dollar — stash it as the
    #     LaTeX ``\$`` (renders "$") instead of letting step 4 escape the
    #     backslash separately into a visible ``\textbackslash{}\$``.
    s = re.sub(r"\\\$", lambda m: _stash(r"\$"), s)
    # 2c. An author-escaped ``\*`` means a literal star — the escape the
    #     lint's italic_star advice names (utils/house_style) — stashed as
    #     ``\textasteriskcentered`` for the same reason as ``\$``.
    s = re.sub(r"\\\*", lambda m: _stash(r"\textasteriskcentered{}"), s)
    # 3. sub/sup BEFORE escaping (the angle brackets must not be escaped).
    s = _HTML_SUB.sub(
        lambda m: _stash(f"\\textsubscript{{{_latex_escape(m.group(1))}}}"), s
    )
    s = _HTML_SUP.sub(
        lambda m: _stash(f"\\textsuperscript{{{_latex_escape(m.group(1))}}}"), s
    )
    # 3b. Abbreviations → \gls (first use) / \glstip tooltip (later uses),
    #     stashed, on the raw prose (the docx exporter's matcher).
    s = _glsify(s, ctx, preceding, _stash)
    # 3c. Bare internal handles (``pa57151`` — no brackets): the web reader
    #     autolinks them; a cite-kind handle takes the bracketed form's
    #     dispatch, other records splice their title — a raw ``pa<id>``
    #     never leaks into the PDF (gr606571).
    s = _BARE_HANDLE.sub(lambda m: _bare_handle_tex(m, ctx, _stash), s)
    # 4. Escape the remaining prose, then translate any non-ASCII glyphs.
    s = _encode_unicode(_latex_escape(s))
    # 5. Bold then italic (the * survived escaping — not a LaTeX special).
    #    Bold first so a ``**…**`` run is consumed before single-* italic.
    s = _MD_BOLD.sub(r"\\textbf{\1}", s)
    s = _MD_ITALIC.sub(r"\\emph{\1}", s)

    # Remaining prose stars are literal (including adsorbate notation).
    # Use the same glyph as the author's \* escape; math and inline code
    # remain in the stash so their stars retain their original meaning.
    s = s.replace("*", r"\textasteriskcentered{}")

    # 6b. Two math spans restored back-to-back would abut as ``…$$…`` — TeX
    #     reads that as a display-math opener ("Display math should end with
    #     $$"; nano-computer's authored ``$∼$$2^30$``). Separate adjacent
    #     placeholders with ``{}`` when the left one ends and the right one
    #     begins with a live ``$``.
    def _sep_adjacent_math(m: re.Match[str]) -> str:
        left, right = stash[int(m.group(1))], stash[int(m.group(2))]
        if left.endswith("$") and right.startswith("$"):
            return f"\x00{m.group(1)}\x00{{}}"
        return m.group(0)

    s = re.sub(r"\x00(\d+)\x00(?=\x00(\d+)\x00)", _sep_adjacent_math, s)
    # 7. Restore the stashed verbatim spans — iteratively: a span stashed in
    #    an earlier step can sit INSIDE a later-stashed span (math inside
    #    inline code, e.g. `` `…[PEG$_{7nm}$]…` ``), so a single pass leaves
    #    its \x00i\x00 placeholder behind — NUL bytes LuaTeX rejects with
    #    "Text line contains an invalid character". Nesting only ever points
    #    at EARLIER stash entries, so len(stash) passes is a hard bound.
    placeholder = re.compile(r"\x00(\d+)\x00")
    for _ in range(len(stash) + 1):
        s, n = placeholder.subn(lambda m: stash[int(m.group(1))], s)
        if not n:
            break
    return s


def _render_reference(m: re.Match[str], ctx: _Ctx) -> str:
    """Render one matched inline reference to LaTeX. Citations collect
    their slug into ``ctx.cited``. Authoring links / bare thought mentions
    render to nothing (provenance only, never a citation)."""
    if m.group("auth") is not None:
        return ""  # [[…]] authoring link — provenance only
    if m.group("disp") is not None:
        return _render_target(m.group("tgt"), m.group("disp"), ctx)
    if m.group("bare") is not None:
        tgt = m.group("bare") + (m.group("sel") or "")
        return _render_target(tgt, None, ctx, pin=m.group("pin"))
    if m.group("ref") is not None:
        kind, raw_id = m.group("kind"), m.group("id")
        if kind == "paper":
            return _cite(raw_id, ctx)
        if kind not in mentions.LINKIFY_KINDS and not handle_registry.is_known_kind(
            kind
        ):
            # ``doi:10.1002/…`` etc. is prose, not a precis kind — keep it
            # (gr493193); a real kind (think:/plan:/…) stays dropped.
            return _encode_unicode(_latex_escape(m.group(0)))
        return ""  # bare memory:/think:/… — not citeable, drop
    if m.group("bare_conv") is not None:
        return ""
    if m.group("bare_paper") is not None:
        slug = m.group("bare_paper").split("~", 1)[0]
        return _cite(slug, ctx)
    if m.group("bcite") is not None:
        # A bare citable handle (``pa57151`` left unbracketed in prose,
        # gr606572): cite it like the ``[pa<id>]`` form. An unresolved or
        # non-live token stays literal — it may be prose.
        tgt = m.group("bcite")
        parsed = handle_registry.parse(tgt)
        if parsed is not None and (parsed[0] == "finding" or _handle_cite(tgt, ctx)[0]):
            return _render_target(tgt, None, ctx)
        return _encode_unicode(_latex_escape(tgt))
    if m.group("rawcite") is not None:
        hm = _RAWCITE_HANDLE.match(m.group("rawcite"))
        rendered = _render_target(hm.group(0), None, ctx) if hm else ""
        if rendered:
            return rendered
        # Unresolvable handle — keep the pasted line rather than dropping it.
        ctx.dropped_cite = False
        return _encode_unicode(_latex_escape(m.group(0)))
    return ""


def _draft_xref(dc: str, surface: str | None, ctx: _Ctx) -> str:
    """An intra-draft chunk cross-ref (``dc<id>``) → ``\\cref`` / hyperref,
    downgraded to text + a warning when the chunk isn't live in this draft
    (:func:`walker.resolve_xref`; cleveref numbers it at compile time)."""
    xref = walker.resolve_xref(
        dc,
        surface,
        live=ctx.known_handles,
        numbers=None,
        warnings=ctx.warnings,
        dead=lambda d: walker.dead_xref(
            ctx.store, d, ctx.known_handles, ctx._dead_xref_cache
        ),
        placement=ctx.xref_pass,
        citing=ctx.cursor.dc,
    )
    sink: list[str] = []
    LatexRenderer(ctx).xref(sink, xref)
    return "".join(sink)


_CREF = re.compile(r"\\cref\{([^{}]*)\}")
_CITE_MARK_END = re.compile(r"\\cite(?:\[[^\]]*\])?\{[^{}]*\}$")


def _polish_xrefs(s: str, paged: frozenset[str] = frozenset()) -> str:
    """Post-pass over one rendered chunk's ``\\cref`` marks: merge adjacent
    runs into one ``\\cref{a,b}`` (cleveref prints "sections 1 and 2"),
    space a ``\\cref`` off a directly preceding ``\\cite`` mark (and its
    ``{\\scriptsize …}`` link run), and capitalise to ``\\Cref`` at the
    start of the chunk or a sentence (the :func:`_glsify` rule). A mark's
    section-resolving targets (``dc`` handles in ``paged``,
    :attr:`_Ctx.page_xrefs`) pick up ``~(\\cpageref{…})`` — the page
    marker that lets a draft reader find the section by page (gr690475);
    a mixed run keeps the pages of its section members."""
    if "\\cref{" not in s and "\\precisrel{" not in s:
        return s
    items: list[str | tuple[str, ...]] = []
    last = 0
    for m in _CREF.finditer(s):
        items += [s[last : m.start()], (m.group(1),)]
        last = m.end()
    items.append(s[last:])

    def cref(item: tuple[str, ...]) -> str:
        pages = ",".join(
            label for label in item if label.removeprefix("chunk:") in paged
        )
        return f"\\cref{{{','.join(item)}}}" + (
            f"~(\\cpageref{{{pages}}})" if pages else ""
        )

    s = "".join(
        item if isinstance(item, str) else cref(item)
        for item in walker.merge_xref_runs(items)
    )
    out: list[str] = []
    pos = 0
    for m in re.finditer(r"\\cref\{|\\precisrel\{(above|below)\}", s):
        pre = s[pos : m.start()]
        head = "".join(out) + pre
        if head.endswith("}"):
            # walk back over a trailing ``{\\scriptsize …}`` link run
            depth, i = 0, len(head) - 1
            while i >= 0:
                if head[i] == "}":
                    depth += 1
                elif head[i] == "{":
                    depth -= 1
                    if depth == 0:
                        break
                i -= 1
            base = (
                head[:i] if i >= 0 and head[i:].startswith("{\\scriptsize ") else head
            )
            if _CITE_MARK_END.search(base):
                pre += " "
                head += " "
        out.append(pre)
        if m.group(1):  # the word for a reference into the own section
            word = m.group(1)
            out.append(word.capitalize() if _abbrev.at_sentence_start(head) else word)
        elif _abbrev.at_sentence_start(head):
            out.append("\\Cref{")
        else:
            out.append("\\cref{")
        pos = m.end()
    out.append(s[pos:])
    return "".join(out)


def _handle_cite(tgt: str, ctx: _Ctx) -> tuple[str | None, bool]:
    """A paper handle (``pc<chunk_id>`` / ``pa<ref_id>``) → ``(cite_key,
    is_si)``, via the one resolver. ``(None, False)`` if it doesn't resolve to
    a live paper. ``is_si`` is True when the handle sits in a supplementary
    record and the key is its parent's."""
    hit = walker.resolve_cite_handle(ctx.store, tgt)
    return (None, False) if hit is None else (hit[0], hit[2])


def _handle_cite_key(tgt: str, ctx: _Ctx) -> str | None:
    """:func:`_handle_cite` without the SI flag."""
    return _handle_cite(tgt, ctx)[0]


def _resolve_si_slug(slug: str, ctx: _Ctx) -> tuple[str, bool]:
    """A bare cite slug → ``(slug_to_cite, is_si)``
    (:func:`walker.resolve_si_slug`, memoised on ``ctx``); a record whose DOI
    an already cited record has takes that record's key
    (:class:`walker.DoiAliases`)."""
    key, is_si = walker.resolve_si_slug(
        slug,
        ctx.store,
        si_cache=ctx._si_slug_cache,
        target_cache=ctx._cite_target_cache,
        warnings=ctx.warnings,
    )
    return ctx.doi_aliases.canonical(key), is_si


def _conjunct_cite_keys(store: Any, hub_ref_id: int) -> list[str]:
    """Union of the cite_keys of a composite hub's ``conjunct-of`` atoms
    (the atoms point at the hub), in atom ref_id order, deduped. ``[]`` when
    the finding has no atoms or none is citable."""
    from precis.taproot.cite import finding_cite_keys
    from precis.taproot.seniority import conjunct_atoms_bulk

    try:
        atoms = conjunct_atoms_bulk(store, [hub_ref_id]).get(hub_ref_id, [])
    except Exception:  # pragma: no cover — store without a pool / hiccup
        return []
    keys: list[str] = []
    for atom in atoms:
        for k in finding_cite_keys(store, atom).cite_keys:
            if k not in keys:
                keys.append(k)
    return keys


def _finding_keys(
    store: Any, pk: int, tgt: str, pin: str | None, warnings: list[str]
) -> tuple[list[str], Any, str | None]:
    from precis.taproot.cite import apply_pin, finding_cite_keys

    fc = finding_cite_keys(store, pk)
    keys = fc.cite_keys
    if not keys:
        keys = _conjunct_cite_keys(store, pk)
    op, handles = mentions.parse_pin_suffix(pin)
    if op is not None:
        if fc.is_hub and fc.evidence is not None:
            result = apply_pin(
                store,
                label=tgt,
                op=op,
                handles=handles,
                derived_cite_keys=keys,
                evidence=fc.evidence,
            )
            keys = result.cite_keys
            warnings.extend(detail for _status, detail in result.warnings)
            if result.diverged and result.divergence:
                warnings.append(result.divergence)
        else:
            warnings.append(
                f"pin on {tgt} ignored — pins only apply to a Taproot claim hub cite"
            )
    return keys, fc, op


def finding_retraction_keys(store: Any, handle: str, pin: str | None) -> list[str]:
    """Resolve sources of a finding at a citation site."""
    parsed = handle_registry.parse(handle)
    if parsed is None:
        return []
    keys, _, _ = _finding_keys(store, parsed[2], handle, pin, [])
    return keys


def _render_finding_cite(tgt: str, pin: str | None, ctx: _Ctx) -> str:
    """A finding handle (``fi<id>``) → its bibliographic cite_key(s), via
    the ONE shared resolver (:func:`precis.taproot.cite.finding_cite_keys`,
    also used by ``precis resolve``). A plain finding resolves to its
    primary cite_key once chase establishes it (merging with a direct
    cite of that paper), else its ``pub_id`` placeholder. A Taproot claim
    hub (``TAPROOT:claim``, a "living citation") instead resolves to its
    *currently derived* ``establishes`` originator(s), falling back to
    corroborators — the same hub cite improves on the next export as the
    evidence graph grows. Empty when the target doesn't resolve to a
    live finding, or a hub has no resolvable evidence yet.

    ``pin`` (Taproot slice A2, Phase 2, via
    :data:`precis.utils.mentions.BARE_BRACKET_REF_PATTERN`'s optional
    group) overrides/extends a HUB's derived cite_keys through the ONE
    shared :func:`precis.taproot.cite.apply_pin` policy (same as
    ``precis resolve``'s base32-token pin, so behaviour is identical
    wherever written). A pin on a non-hub finding is meaningless
    (nothing to override) and is dropped with a warning, not an error."""
    if ctx.store is None:
        return ""
    parsed = handle_registry.parse(tgt)
    if parsed is None:
        return ""
    _kind, _is_chunk, pk = parsed
    keys, fc, op = _finding_keys(ctx.store, pk, tgt, pin, ctx.warnings)
    seen = ctx.claim_cites.setdefault(pk, [])
    rendered_keys = keys
    if ctx.footnote_refs and fc.is_hub and fc.evidence is not None:
        # The rich footnote carries the trust state on its own Issues line
        # (and its internal ctx.trust.resolve keeps the end-matter list /
        # override audit in sync) — appending the inline mark too would
        # print the same trust text twice. A pin, when present, adjusted
        # the *citation* keys above; the footnote deliberately still lists
        # the hub's full derived evidence — a pin overrides what gets
        # cited, never what the evidence graph holds.
        return _hub_footnote(pk, fc.evidence, ctx) + _retraction_tex(ctx, tuple(keys))
    trust = _trust_mark_latex(ctx, pk)
    # \x05 tells :func:`_merge_adjacent_cites` the mark carries a trust mark
    # (never dropped as a repeat); it strips the sentinel.
    cite = _cite_keys(keys, ctx)
    rendered = cite + (_TRUST_SENTINEL + trust if trust and "\x01<" in cite else trust)
    walker.record_claim_keys(
        seen, rendered_keys, ctx.cited, lambda k: _resolve_si_slug(k, ctx)[0]
    )
    if not keys and op is None:
        ctx.warnings.append(
            f"cite [{tgt}]: no citable source "
            "(conjunction hub without sourced conjuncts)"
        )
        ctx.dropped_cite = not rendered
    return rendered


def _trust_mark_latex(ctx: _Ctx, finding_ref_id: int) -> str:
    """The inline trust mark appended after a finding-backed cite
    (the trust-surfaces export marking). Empty for a clean citation — AC 6
    requires byte-identical content to today. Unverified gets a
    ``\\textsuperscript{?}`` flag plus a bracketed note; unsupported gets
    the louder bold bracket. Resolved (and cached / accumulated for the
    end-matter list) via :func:`precis.taproot.trust.claim_trust`, the ONE
    mapping this and the docx exporter both read.

    "Export always works, always marks" (the decided trust-surfaces
    policy — no refusing/strict mode): any resolution failure (malformed
    ``meta``, a store hiccup) degrades to no mark rather than aborting an
    export that previously worked."""
    if ctx.trust is None:
        return ""
    try:
        state = ctx.trust.resolve(finding_ref_id)
    except Exception:  # pragma: no cover — store hiccup / malformed meta
        return ""
    if state.label == "clean":
        return ""
    if state.label == "unsupported":
        return f"\\textbf{{{_tex(UNSUPPORTED_MARK_TEXT)}}}"
    # Calm marker per label (ASCII-safe superscript; the bracket lead word
    # from mark_text carries the full distinction).
    marker = {"abstract": "A", "vouched": "v"}.get(state.label, "?")
    return f"\\textsuperscript{{{marker}}}{_tex(mark_text(state))}"


def _render_target(
    tgt: str, surface: str | None, ctx: _Ctx, *, pin: str | None = None
) -> str:
    """Render a bracket reference target (``dc<id>`` / ``pc<id>`` / ``§slug~n``
    / legacy ``¶h`` / URL).

    A cross-ref whose handle isn't a live chunk in this draft is
    **downgraded** to its surface text (or the literal handle) + a
    warning — never a dangling ``\\cref`` (which would compile to a ``??``
    and break determinism / linkcheck)."""
    # universal handle: ``[dc41]`` (this draft) → cross-ref;
    # ``[pc10]`` / ``[pa5]`` (a paper) → a citation; a computational-evidence
    # handle (:data:`precis.utils.mentions.COMPUTED_EVIDENCE_KINDS`, e.g.
    # ``[st12]``) renders as plain text (real grounding, not a bibliography
    # entry); a record handle for a thought (``[me5]``) is provenance-only
    # → dropped.
    if ctx.audience is not None:
        record = ctx.audience.reference(tgt, surface)
        if record is not None:
            if record.url:
                return _tex_url(record.url, record.text)
            note = _tex(record.footnote)
            if ctx.moving_arg:
                ctx.supplement_notes.append(f"{_tex(record.text)}: {note}")
                rendered_record = _tex(record.text) + r"\protect\footnotemark{}"
            else:
                rendered_record = _tex(record.text) + f"\\footnote{{{note}}}\x02"
            if record.citation:
                if ctx.patent_mode:
                    return rendered_record + _inline_source_cite(
                        tgt, "paper", surface, ctx
                    )
                slug, via_si = _handle_cite(tgt, ctx)
                if slug:
                    rendered_record += _cite(slug, ctx, si=via_si)
            return rendered_record
    parsed = handle_registry.parse(tgt)
    if parsed is not None and parsed[1]:
        # A chunk handle's ``~<table-sel>`` is row/cell detail the dispatch
        # paths don't read — dispatch on the chunk itself so e.g.
        # ``[dc41~r2k7]`` still resolves its cross-ref.
        base, sel = handle_registry.split_selector(tgt)
        if sel is not None:
            tgt = base
    elif parsed is None and "~" in tgt:
        # ``<record>~<sel>`` isn't a handle; when the base resolves the
        # selector is display/navigation only (the audience link above
        # already carried it) and the base dispatches as if written bare —
        # ``pa5~3`` cites ``pa5``, ``dc41~3`` cross-refs ``dc41``.
        base, sel = handle_registry.split_selector(tgt)
        if sel is not None:
            base_parsed = handle_registry.parse(base)
            if base_parsed is not None:
                parsed, tgt = base_parsed, base
    if parsed is not None:
        kind, is_chunk, _pk = parsed
        if kind in ("paper", "patent"):
            if ctx.patent_mode:
                return _inline_source_cite(tgt, kind, surface, ctx)
            slug, via_si = _handle_cite(tgt, ctx)
            if not slug:
                return ""
            if ctx.footnote_refs:
                # reMarkable mode: a chunk-addressed handle (``pc<id>``)
                # carries the specific chunk we resolve for the excerpt;
                # a bare record handle (``pa<id>`` / a patent) has none.
                excerpt = ""
                if is_chunk and ctx.store is not None:
                    uc = ctx.store.drafts.universal_chunk(tgt)
                    if uc:
                        excerpt = uc.get("text") or ""
                return _source_footnote(slug, kind, excerpt, ctx, si=via_si, source=tgt)
            return _cite(slug, ctx, si=via_si)
        if kind == "finding":
            return _render_finding_cite(tgt, pin, ctx)
        if kind == "draft" and is_chunk:
            return _draft_xref(tgt, surface, ctx)
        if kind in mentions.COMPUTED_EVIDENCE_KINDS:
            # Computational evidence (a simulation structure, a calc/math
            # worksheet, a computed reaction pathway) — real grounding, just
            # not a bibliography entry, so render as plain text (authored
            # display text, or the literal handle) same as the legacy-handle
            # downgrade below, instead of silently dropping the citation.
            return _encode_unicode(_latex_escape(surface or tgt))
        # ``[text](<record>)``: the record is provenance but the authored
        # display text is body prose — print it (the web links it).
        return _encode_unicode(_latex_escape(surface)) if surface else ""
    if tgt.startswith("¶"):  # legacy base-58 chunk handle
        dc = walker.resolve_legacy(
            tgt[1:],
            ctx.legacy_to_dc,
            accept_dc=False,
            known=None,
            warnings=ctx.warnings,
        )
        if dc is None:
            return _encode_unicode(_latex_escape(surface or tgt))
        return _draft_xref(dc, surface, ctx)
    if tgt.startswith("§"):
        cm = DRAFT_CITE_PATTERN.fullmatch(tgt)
        if cm is not None:
            # Keep the ~n chunk suffix on the slug — _cite drops it for the
            # cite key but reMarkable mode uses it to quote the paper chunk.
            return _cite(cm.group("slug") + (cm.group("chunk") or ""), ctx)
        return _encode_unicode(_latex_escape(surface)) if surface else ""
    if tgt.startswith(("http://", "https://")):
        if surface:
            return f"\\href{{{tgt}}}{{{_encode_unicode(_latex_escape(surface))}}}"
        return f"\\url{{{tgt}}}"
    # Universal handles single-bracket handles (dc/pc/pa) are handled above via
    # handle_registry.parse(); anything else is provenance-only — though an
    # authored ``[text](…)`` surface is still body prose, so it prints.
    return _encode_unicode(_latex_escape(surface)) if surface else ""


def _inline_source_cite(tgt: str, kind: str, surface: str | None, ctx: _Ctx) -> str:
    """Patent-spec mode: render a prior-art reference **in-text** (no
    ``\\cite`` / no bibliography). A display-link's authored text wins
    (WYSIWYG — what you proofread is what compiles); otherwise a patent
    formats to its citation string ("U.S. Patent No. …") and a paper to a
    light ``(Author, Year)``."""
    slug = _handle_cite_key(tgt, ctx)
    if surface:
        mark = _retraction_tex(ctx, (slug,)) if slug else ""
        return _encode_unicode(_latex_escape(surface)) + mark
    if not slug or ctx.store is None:
        return ""
    ref = ctx.store.get_ref(kind=kind, id=slug)
    if ref is None:
        return _encode_unicode(_latex_escape(slug))
    if kind == "patent":
        text = render_patent_citation(getattr(ref, "meta", None), slug)
    else:
        text = render_paper_inline_citation(ref)
    return _encode_unicode(_latex_escape(text)) + _retraction_tex(ctx, (slug,))


def _inline_paper_by_slug(slug: str, ctx: _Ctx) -> str:
    """Patent-spec mode for a bare paper cite (``§slug`` / ``paper:slug`` /
    a raw cite_key) that arrives without a handle: resolve the slug and
    render its in-text ``(Author, Year)`` instead of ``\\cite``."""
    if ctx.store is None:
        return _encode_unicode(_latex_escape(slug))
    ref = ctx.store.get_ref(kind="paper", id=slug)
    text = render_paper_inline_citation(ref) if ref is not None else slug
    return _encode_unicode(_latex_escape(text)) + _retraction_tex(ctx, (slug,))


def _cite_urls(
    identifier: str, *, doi_links: bool, library_links: bool, search_url: str
) -> tuple[str, str]:
    """``(doi_link, library_link)`` for one paper's identifier (a DOI, or an
    ``arxiv:`` id): ``doi_link`` is ``https://doi.org/<doi>`` (the arXiv
    abstract page for an arXiv-only paper), ``library_link`` this install's
    discovery search (:mod:`precis.utils.paper_links`). Each is ``""`` when
    its switch is off or the identifier can't build it."""
    doi_link = doi_url(identifier) if doi_links else ""
    lib_link = (
        uol_url(identifier, search_url_template=search_url) if library_links else ""
    )
    return doi_link, lib_link


def _cite_tex(group: walker.CiteGroup) -> str:
    """The biblatex command for one resolved mark: ``\\cite{a,b}``;
    ``\\cite[SI]{parent}`` for a single SI key; the multicite
    ``\\cites{a}[SI]{parent}\\relax`` when only some keys are SI (``\\relax``
    ends the argument scan, else biblatex swallows a following link group
    as one more key)."""
    keys = group.keys
    if len(keys) == 1:
        return f"\\cite[SI]{{{keys[0]}}}" if group.si[0] else f"\\cite{{{keys[0]}}}"
    if any(group.si):
        body = "".join(
            f"[SI]{{{k}}}" if si else f"{{{k}}}"
            for k, si in zip(keys, group.si, strict=True)
        )
        return f"\\cites{body}\\relax"
    return f"\\cite{{{','.join(keys)}}}"


def _cite_mark(group: walker.CiteGroup, ctx: _Ctx) -> str:
    """The mark's TeX plus a private sentinel naming it; the paragraph's
    :func:`_merge_adjacent_cites` turns it into the final grouped mark and
    its link group."""
    idx = ctx._cite_mark_ids.get(group)
    if idx is None:
        idx = ctx._cite_mark_ids[group] = len(ctx._cite_marks)
        ctx._cite_marks.append(group)
    return f"{_cite_tex(group)}\x01<{idx}>\x01"


#: List container kind → LaTeX environment (migration 0037).
_LIST_ENV = {"ulist": "itemize", "olist": "enumerate"}

#: ``meta.language`` tag (lowercase) → the ``language=`` spelling the
#: bundled listings package defines. An unknown ``language=`` name is a
#: listings *error*, so a tag outside this map falls back to a plain
#: verbatim block rather than failing the PDF (gr592769).
_LISTINGS_LANGUAGES = {
    "bash": "bash",
    "c": "C",
    "c++": "C++",
    "caml": "Caml",
    "cobol": "Cobol",
    "delphi": "Delphi",
    "eiffel": "Eiffel",
    "erlang": "erlang",
    "fortran": "Fortran",
    "haskell": "Haskell",
    "html": "HTML",
    "java": "Java",
    "ksh": "ksh",
    "lisp": "Lisp",
    "lua": "Lua",
    "make": "make",
    "matlab": "Matlab",
    "ml": "ML",
    "octave": "Octave",
    "oz": "Oz",
    "pascal": "Pascal",
    "perl": "Perl",
    "php": "PHP",
    "prolog": "Prolog",
    "python": "Python",
    "r": "R",
    "ruby": "Ruby",
    "sh": "sh",
    "sql": "SQL",
    "tcl": "tcl",
    "tex": "TeX",
    "vbscript": "VBScript",
    "verilog": "Verilog",
    "vhdl": "VHDL",
    "xml": "XML",
    "xslt": "XSLT",
}


def _lstlisting_language(chunk: Any) -> str:
    """``[language=<name>]`` for a code/listing chunk's ``meta.language``
    tag, ``""`` when absent or unrecognised — listings errors on an
    unknown name, and verbatim-without-highlight beats a failed export."""
    meta = getattr(chunk, "meta", None)
    lang = meta.get("language") if isinstance(meta, dict) else None
    name = (
        _LISTINGS_LANGUAGES.get(lang.strip().lower()) if isinstance(lang, str) else None
    )
    return f"[language={name}]" if name else ""


def _retraction_tex(ctx: _Ctx, keys: tuple[str, ...]) -> str:
    labels = ctx.retraction_marks.citation_labels(
        ctx.store, keys, ctx.cursor.dc, ctx.cursor.text
    )
    return r" \textbf{[" + _tex("; ".join(labels)) + "]}" if labels else ""


class LatexRenderer:
    """The LaTeX :class:`walker.Renderer`: formats resolved values as TeX
    into a ``list[str]`` sink."""

    def __init__(self, ctx: _Ctx) -> None:
        self.ctx = ctx

    def cite_group(self, sink: list[str], group: walker.CiteGroup) -> None:
        sink.append(_cite_tex(group) + _retraction_tex(self.ctx, group.keys))

    def term(self, sink: list[str], use: _abbrev.Use) -> None:
        """The glossary call (:func:`_gls_use`). A bare heading use is
        ``\\glsfmtshort``, which does not index, so its key is queued for
        the ``\\glsadd`` after the heading (:func:`_heading_glsadd`)."""
        key = self.ctx.keymap[use.short]
        if use.mode == "bare" and key not in self.ctx.heading_keys:
            self.ctx.heading_keys.append(key)
        sink.append(_gls_use(use, self.ctx.keymap))

    def xref(self, sink: list[str], xref: walker.Xref) -> None:
        """``\\cref`` (cleveref numbers it), ``\\hyperref`` around the
        author's surface, neutral text for a dead target; a reference into
        the citing chunk's own section is the word ``above`` / ``below``
        (a private mark :func:`_polish_xrefs` turns into text, capitalised
        at a sentence start)."""
        dc = xref.dc
        if not xref.live:
            sink.append(
                _encode_unicode(
                    _latex_escape(
                        xref.surface or xref.fallback or walker.DEAD_XREF_TEXT
                    )
                )
            )
        elif xref.surface:
            surface = _encode_unicode(_latex_escape(xref.surface))
            sink.append(f"\\hyperref[chunk:{dc}]{{{surface}}}")
        elif xref.relative is not None:
            sink.append(f"\\precisrel{{{xref.relative}}}")
        elif dc in self.ctx.paragraph_handles:
            # ``\\paragraph`` is unnumbered: ``\\cref`` would print the parent
            # section's number, so name the heading instead; the page
            # marker still says where it sits (gr690475; the poster has
            # no pages to find it by).
            sink.append(f"\\nameref{{chunk:{dc}}}")
            if not self.ctx.poster:
                sink.append(f"~(\\cpageref{{chunk:{dc}}})")
        else:
            sink.append(f"\\cref{{chunk:{dc}}}")
            if (
                not self.ctx.poster
                and self.ctx.xref_pass is not None
                and self.ctx.xref_pass.types.get(dc) in walker.XREF_SECTION_TYPES
            ):
                # A section number alone leaves the reader hunting: the
                # page marker is appended at ``\\cref``-merge time
                # (:func:`_polish_xrefs`, ctx.page_xrefs).
                self.ctx.page_xrefs.add(dc)

    code_kinds = frozenset({"listing", "code"})
    aside_kinds = frozenset({"aside", "box"})

    @staticmethod
    def _label(c: Any) -> str:
        return f"\\label{{chunk:{c.dc}}}"

    def title(self, sink: list[str], chunk: Any | None) -> None:
        """``\\maketitle`` prints the title; the seeded title chunk keeps
        only its label (a cross-ref to it still resolves)."""
        if chunk is not None:
            self.anchor(sink, chunk)

    def anchor(self, sink: list[str], chunk: Any) -> None:
        # term + Glossary heading don't render as body — but keep an
        # invisible label so any [¶handle] cross-ref to them still
        # resolves (to the glossary) rather than dangling.
        sink.append(f"\\phantomsection{self._label(chunk)}%")

    def list_open(self, sink: list[str], chunk: Any, kind: str, level: int) -> None:
        # the container carries no prose; its items do
        sink.append(f"\\begin{{{_LIST_ENV[kind]}}}")

    def list_close(self, sink: list[str], kind: str) -> None:
        sink.append(f"\\end{{{_LIST_ENV[kind]}}}")

    def list_item(self, sink: list[str], chunk: Any, kind: str, level: int) -> None:
        body = _render_inline(chunk.text or "", self.ctx)
        sink += [f"\\item {body}{self._label(chunk)}", ""]

    def table(self, sink: list[str], chunk: Any) -> None:
        sink += [*_render_table(chunk, self.ctx, self._label(chunk)), ""]

    def figure(self, sink: list[str], chunk: Any) -> None:
        sink += [*_render_figure(chunk, self.ctx, self._label(chunk)), ""]

    def heading(self, sink: list[str], chunk: Any, info: walker.HeadingInfo) -> None:
        """``\\section``/``\\subsection``/``\\subsubsection`` by depth (deeper:
        a run-in ``\\paragraph``); cleveref numbers it at compile time."""
        ctx = self.ctx
        if walker.is_separator_heading(chunk):
            # Silent separator (the scene-break style): a centred break
            # glyph — no sectioning command, so no number and no ToC
            # entry, and the label stays with the enclosing section.
            sink += [
                r"\par\bigskip",
                r"\begin{center}* * *\end{center}",
                r"\bigskip",
                "",
            ]
            return
        title = _render_moving_arg(chunk.text or "", ctx, heading=True)
        label = self._label(chunk) + _heading_glsadd(ctx)
        if ctx.poster:
            # In-block subheading: bold run-in line, never \section —
            # the beamer block title IS the section heading.
            sink.append(
                f"\\par\\medskip\\phantomsection{label}{{\\bfseries {title}}}\\par"
            )
        else:
            cmd = _SECTION_CMD[min(info.depth, len(_SECTION_CMD) - 1)]
            if info.back_matter and cmd != "paragraph":
                # unnumbered journal back matter, still listed in the TOC
                sink.append(f"\\{cmd}*{{{title}}}{label}")
                sink.append(f"\\addcontentsline{{toc}}{{{cmd}}}{{{title}}}")
            else:
                sink.append(f"\\{cmd}{{{title}}}{label}")
        sink.append("")

    def code(self, sink: list[str], chunk: Any) -> None:
        # Code is verbatim — no inline rendering / escaping.
        sink += [
            f"% {self._label(chunk)[1:]}",
            f"\\begin{{lstlisting}}{_lstlisting_language(chunk)}",
            chunk.text or "",
            "\\end{lstlisting}",
            "",
        ]

    def aside(self, sink: list[str], chunk: Any) -> None:
        body = _render_inline(chunk.text or "", self.ctx)
        label = self._label(chunk)
        sink += [f"\\begin{{precisaside}}{label}{body}\\end{{precisaside}}", ""]

    def equation(
        self,
        sink: list[str],
        chunk: Any,
        body: str,
        number: int | None,
        starred: bool,
    ) -> None:
        """A numbered ``equation`` (cleveref numbers it; ``number`` unused)."""
        if not starred:
            sink += [*_render_equation(body, chunk.dc), ""]
            return
        # starred escape hatch: strip the marker, render unnumbered
        # through the ordinary math path (byte-identical to a plain
        # $$…$$ paragraph today).
        rendered = _render_inline(f"$${body}$$", self.ctx)
        sink += [f"{rendered}{self._label(chunk)}", ""]

    def paragraph(self, sink: list[str], chunk: Any) -> None:
        # paragraph and friends; the blank line → paragraph break
        body = _render_inline(chunk.text or "", self.ctx)
        sink += [f"{body}{self._label(chunk)}", ""]

    @staticmethod
    def back_matter(sink: list[str], name: str, block: str) -> None:
        """One pre-rendered back-matter block into the document's lines."""
        # ``\printglossaries``/``\printbibliography`` stay tight to the
        # body or each other; the optional prose sections get a blank line.
        sink.extend([block] if block.startswith("\\print") else ["", block])


def _cite(slug: str, ctx: _Ctx, *, si: bool = False) -> str:
    # A supplementary-information record cites as its PARENT with the
    # postnote "SI": ``\cite[SI]{parent}``. ``si=True`` means the caller
    # already resolved to the parent (handle path).
    # Cite the PAPER, not the chunk: ``a~3`` / ``a~9`` → one \cite{a} and
    # one bib entry (biblatex collapses repeated cites; build_bib resolves
    # the bare slug). The ``~n`` chunk ordinal is dropped for the cite key
    # but kept for the reMarkable footnote excerpt.
    base, _, chunk_ord = slug.partition("~")
    if ctx.patent_mode:
        # A patent specification has no bibliography — every source is
        # cited in the running text.
        return _inline_paper_by_slug(base, ctx)
    if ctx.footnote_refs:
        excerpt, source = _slug_chunk_excerpt(base, chunk_ord, ctx)
        key, resolved_si = _resolve_si_slug(base, ctx)
        return _source_footnote(
            key, "paper", excerpt, ctx, si=si or resolved_si, source=source
        )
    base, resolved_si = _resolve_si_slug(base, ctx)
    group = walker.register_group([(base, si or resolved_si)], ctx.cited, ctx.si_cited)
    return _cite_mark(group, ctx)


def _cite_keys(keys: list[str], ctx: _Ctx) -> str:
    """Render a finding's resolved cite_key(s)
    (:func:`_render_finding_cite`) — the multi-key case a Taproot claim
    hub with several derived originators needs.

    ``[]`` → no cite (unresolvable/in-flight, unchanged from before hubs
    existed). Exactly ONE key stays on the existing single-cite
    :func:`_cite` path byte-for-byte (zero regression risk for an
    ordinary finding). More than one key registers every base key on
    ``ctx.cited`` (:func:`build_bib` emits each) and emits one combined
    ``\\cite{k1,k2}`` — except patent/footnote mode, which has no
    multi-key form and falls back to per-key :func:`_cite` concatenation
    (hubs are rare there; correctness over polish).

    A supplementary-information key resolves to its parent's key. A group
    that collapses to a single SI-resolved key renders ``\\cite[SI]{parent}``;
    a group of several distinct keys with an SI-resolved member renders
    biblatex's multicite ``\\cites{a}[SI]{parent}`` (postnote on the SI keys
    only); a group with no SI key stays a plain ``\\cite{a,b}``."""
    if not keys:
        return ""
    if len(keys) == 1:
        return _cite(keys[0], ctx)
    if ctx.patent_mode or ctx.footnote_refs:
        return "".join(_cite(k, ctx) for k in keys)

    # Supplement keys cite as their parent; duplicates collapse.
    # Registered one at a time, so a later key whose DOI an earlier key of the
    # group has (neither cited before) takes that key (:class:`walker.DoiAliases`).
    def resolve(k: str) -> tuple[str, bool]:
        key, si = _resolve_si_slug(k, ctx)
        walker.register(ctx.cited, key)
        return key, si

    pairs = walker.key_group(keys, resolve)
    if len(pairs) == 1:
        return _cite(pairs[0][0], ctx, si=pairs[0][1])
    return _cite_mark(walker.register_group(pairs, ctx.cited, ctx.si_cited), ctx)


#: Longest excerpt (chars) quoted into a reMarkable footnote before it's
#: trimmed to a sentence/word boundary + ellipsis.
_FOOTNOTE_EXCERPT_CHARS = 320


def _slug_chunk_excerpt(base: str, chunk_ord: str, ctx: _Ctx) -> tuple[str, str | None]:
    """The referenced paper chunk's text for a ``[§slug~n]`` / bare
    ``slug~n`` cite (``n`` = the paper chunk ordinal), with its handle. Empty when there's no
    ordinal, no store, or no such paper/chunk."""
    if not chunk_ord.isdigit() or ctx.store is None:
        return "", None
    ref = ctx.store.get_ref(kind="paper", id=base)
    if ref is None:
        return "", None
    try:
        row = ctx.store.drafts.chunk_excerpt_at(ref.id, int(chunk_ord))
        if row is not None:
            chunk_id, text = row
            return text, handle_registry.format_handle("paper", chunk_id, chunk=True)
        return "", None
    except Exception:  # pragma: no cover — store hiccup / missing method
        return "", None


def _footnote_excerpt(text: str, ctx: _Ctx, *, source: str | None = None) -> str:
    """Trim a referenced chunk to a short quotable excerpt and render it as
    LaTeX (prose escaped, math/sub-sup preserved). Empty when there's
    nothing to show."""
    t = " ".join((text or "").split())
    if not t:
        return ""
    if len(t) > _FOOTNOTE_EXCERPT_CHARS:
        cut = t[:_FOOTNOTE_EXCERPT_CHARS]
        end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
        if end >= _FOOTNOTE_EXCERPT_CHARS // 2:
            t = cut[: end + 1]
        else:
            sp = cut.rfind(" ")
            t = (cut[:sp] if sp > 0 else cut) + "…"
    return f"\\emph{{{_render_gap(t, ctx, source=source or 'source footnote')}}}"


def _source_footnote(
    slug: str,
    kind: str,
    excerpt: str,
    ctx: _Ctx,
    *,
    si: bool = False,
    source: str | None = None,
) -> str:
    """reMarkable mode: render a source citation as a **self-contained
    numbered footnote** so a draft reads offline on the tablet without a
    round-trip to the reference list. The footnote is the human cite +
    ``\\cite`` (which prints the bibliography number *and* registers the
    entry — so the footnote's ``[N]`` always matches the end bibliography,
    which the preamble numbers in citation order) + the referenced chunk
    excerpt when the ref addresses a specific chunk."""
    base = ctx.doi_aliases.canonical(slug.split("~", 1)[0])
    walker.register(ctx.cited, base)
    ref = ctx.store.get_ref(kind=kind, id=base) if ctx.store is not None else None
    if kind == "patent":
        line = _tex(render_patent_citation(getattr(ref, "meta", None), base))
    else:
        line = (
            _tex(render_paper_inline_citation(ref)) if ref is not None else _tex(base)
        )
    postnote = "[SI]" if si else ""
    body = f"{line}~\\cite{postnote}{{{base}}}" + _retraction_tex(ctx, (base,))
    exc = _footnote_excerpt(excerpt, ctx, source=source)
    if exc:
        body += f"\\\\ {exc}"
    return f"\\footnote{{{body}}}\x02"  # \x02: adjacency sentinel, see _render_inline


#: The nanopub publish ladder's core rungs, rendered in every hub footnote.
#: A state past ``signed`` (anchored/published) or a terminal one
#: (rejected/superseded/retracted) is appended as an extra bolded rung —
#: the reader still sees the canonical ladder plus where the claim actually
#: sits.
_PUBLISH_RUNGS = ("candidate", "reviewed", "signed")


def _publish_ladder_tex(state: str) -> str:
    rungs = list(_PUBLISH_RUNGS)
    if state not in rungs:
        rungs.append(state)
    return " $\\to$ ".join(
        f"\\textbf{{{_tex(r)}}}" if r == state else _tex(r) for r in rungs
    )


def _hub_publish_info(pk: int, ctx: _Ctx) -> tuple[str, str | None]:
    """``(publish_state, frozen_statement)`` for a claim hub. No publish row
    (nanopub work not started) reads as ``candidate``; the frozen statement is
    the approve-time ``approved_title`` when one exists (what a signature
    covers), else ``None`` and the caller falls back to the live hub title."""
    row = None
    fn = getattr(ctx.store, "nanopub_publish_row", None)
    if callable(fn):
        try:
            row = fn(pk)
        except Exception:  # pragma: no cover — store hiccup
            row = None
    if row is None:
        return "candidate", None
    return str(row.state), (getattr(row, "approved_title", None) or None)


def _frozen_contiguity_flags(pk: int, ctx: _Ctx) -> dict[int, bool]:
    """``{chunk_id: contiguous_group}`` off the hub's live
    ``nanopub_publish`` row's frozen grounding payload
    (``docs/backlog/nanopub-quote-contiguity.md``) — empty when there is
    no publish row, or its payload predates this feature. Degrades to
    empty on any store hiccup, same policy as the rest of this footnote."""
    fn = getattr(ctx.store, "nanopub_publish_row", None)
    if not callable(fn):
        return {}
    try:
        row = fn(pk)
    except Exception:  # pragma: no cover — store hiccup
        return {}
    if row is None:
        return {}
    out: dict[int, bool] = {}
    for p in (row.grounding or {}).get("passages") or []:
        chunk_id, flag = p.get("chunk_id"), p.get("contiguous_group")
        if chunk_id is not None and isinstance(flag, bool):
            out[int(chunk_id)] = flag
    return out


def _paper_contiguity_label(
    paper_ref_id: int, handles: list[str], frozen: dict[int, bool], ctx: _Ctx
) -> str:
    """`` (contiguous excerpt)`` / `` (non-contiguous excerpts)`` appended
    to a paper's title line when the hub grounds it at >=2 passages;
    ``''`` for a single passage (spec: nanopub-quote-contiguity.md's PDF
    export acceptance criterion). Prefers the frozen per-chunk flag off
    the hub's publish row (:func:`_frozen_contiguity_flags`) — the exact
    chunk_ids a reviewer approved, immune to a later re-chunk; falls back
    to a live computation (:func:`precis.nanopub.evidence.passages_contiguous`)
    when no publish row exists yet or its payload doesn't cover every
    quoted chunk here (a draft footnote, or grounding added after
    approval)."""
    chunk_ids: list[int] = []
    for h in handles:
        parsed = handle_registry.parse(h)
        if parsed is not None and parsed[0] == "paper" and parsed[1]:
            chunk_ids.append(parsed[2])
    chunk_ids = sorted(set(chunk_ids))
    if len(chunk_ids) < 2 or ctx.store is None:
        return ""
    flags = {frozen[c] for c in chunk_ids if c in frozen}
    if len(flags) == 1 and all(c in frozen for c in chunk_ids):
        (flag,) = flags
    else:
        try:
            from precis.nanopub.evidence import passages_contiguous

            flag = passages_contiguous(ctx.store, paper_ref_id, chunk_ids)
        except Exception:  # pragma: no cover — store hiccup
            return ""
    return " (contiguous excerpt)" if flag else " (non-contiguous excerpts)"


def _frozen_context_sentences(pk: int, ctx: _Ctx) -> dict[int, str]:
    """Map quoted chunk IDs to context from historical publish rows.

    Uses the same degrade policy as :func:`_frozen_contiguity_flags`.
    """
    fn = getattr(ctx.store, "nanopub_publish_row", None)
    if not callable(fn):
        return {}
    try:
        row = fn(pk)
    except Exception:  # pragma: no cover — store hiccup
        return {}
    if row is None:
        return {}
    out: dict[int, str] = {}
    for p in (row.grounding or {}).get("passages") or []:
        chunk_id, sentence = p.get("chunk_id"), p.get("context_sentence")
        if chunk_id is not None and isinstance(sentence, str) and sentence.strip():
            out[int(chunk_id)] = sentence
    return out


def _paper_context_sentence(handles: list[str], frozen: dict[int, str]) -> str | None:
    """Find historical context by the quoted chunk IDs for this paper."""
    for h in handles:
        parsed = handle_registry.parse(h)
        if parsed is not None and parsed[0] == "paper" and parsed[1]:
            sentence = frozen.get(parsed[2])
            if sentence:
                return sentence
    return None


def _hub_footnote(pk: int, evidence: Any, ctx: _Ctx) -> str:
    """reMarkable mode: render a Taproot claim-hub cite as ONE self-contained
    footnote — the nanopub statement, the publish ladder with the current
    rung bolded, every supporting citation (the source paper's title in
    bold + its DOI URL + its bibliography number, then each grounding
    passage as "excerpt N" in reading order with a text-fragment deep link
    when the frozen ``searchSnip`` exists), and any validation issues on
    record (trust label, citation misses, disputed / integrity-flagged
    sources) — so the claim's full standing reads offline on the tablet.

    The internal ``pc<id>`` chunk handles never appear (gr345703): chunking
    is our segmentation, not a fact about the paper, and a handle means
    nothing to an external reader — the same universal-anchors-only rule the
    signed nanopub artifact follows. Page numbers are deliberately NOT used
    as anchors (``chunks.page_first`` is wrong on a measurable share of
    body chunks).

    Follows the ``_source_footnote`` degrade policy: any per-part store
    hiccup drops that part rather than aborting an export that previously
    worked."""
    hub_ref = None
    if ctx.store is not None:
        try:
            hub_ref = ctx.store.fetch_refs_by_ids([pk]).get(pk)
        except Exception:  # pragma: no cover — store hiccup
            hub_ref = None
    state, frozen = _hub_publish_info(pk, ctx)
    statement = frozen or (getattr(hub_ref, "title", None) or f"finding {pk}")
    # _render_gap, not _tex: a claim sentence / paper title may carry inline
    # math ($C_{60}$) that must pass through, not be escaped to literals.
    label = handle_registry.format_handle("finding", pk)
    statement = _render_gap(" ".join(statement.split()), ctx, source=label)

    # Grounding pc handles, one list per source paper (a paper grounding the
    # claim at two passages shows both handles on its line).
    handles_by_paper: dict[int, list[str]] = {}
    for g in getattr(evidence, "grounding", None) or []:
        bucket = handles_by_paper.setdefault(g.paper_ref_id, [])
        if g.source_handle and g.source_handle not in bucket:
            bucket.append(g.source_handle)

    frozen_contiguity = _frozen_contiguity_flags(pk, ctx)
    frozen_context = _frozen_context_sentences(pk, ctx)
    frozen_snips = _frozen_snips(pk, ctx)
    dois = _paper_dois(
        {e.paper_ref_id for e in (*evidence.originators, *evidence.corroborators)},
        ctx,
    )
    lines: list[str] = []
    issues: list[str] = []
    seen_papers: set[int] = set()
    for edge in (*evidence.originators, *evidence.corroborators):
        if edge.paper_ref_id in seen_papers:
            continue
        seen_papers.add(edge.paper_ref_id)
        handles = _reading_order(
            handles_by_paper.get(edge.paper_ref_id)
            or ([edge.source_handle] if edge.source_handle else []),
            ctx,
        )
        parts = []
        paper = handle_registry.format_handle("paper", edge.paper_ref_id)
        title_tex = _render_gap(
            edge.title or f"paper {edge.paper_ref_id}", ctx, source=f"{paper} title"
        )
        title_tex += _tex(
            _paper_contiguity_label(edge.paper_ref_id, handles, frozen_contiguity, ctx)
        )
        parts.append(f"\\textbf{{{title_tex}}}")
        if edge.year:
            parts.append(f" ({edge.year})")
        doi = dois.get(edge.paper_ref_id)
        if doi:
            parts.append(", " + _tex_url(f"https://doi.org/{doi}"))
        key = _hub_paper_cite_key(edge.paper_ref_id, ctx)
        if key:
            parts.append(f"~\\cite{{{key}}}")
        lines.append("".join(parts))
        # Historical context appears separately from the verbatim passages.
        sentence = _paper_context_sentence(handles, frozen_context)
        if sentence:
            context_tex = _render_gap(
                " ".join(sentence.split()), ctx, source=f"{label} context for {paper}"
            )
            lines.append(f"Context: {context_tex}")
        # The full grounding passage per excerpt, in reading order — the
        # tablet reader sees the exact supporting text, labelled by an
        # ordinal (never the chunk handle) and deep-linked by the frozen
        # snip where one exists: the DOI URL + a text fragment is the
        # locator the snip contract was designed for.
        passages = [(h, _hub_passage_text(h, ctx)) for h in handles]
        passages = [(h, text) for h, text in passages if text]
        for n_excerpt, (h, passage) in enumerate(passages, start=1):
            excerpt_label = f"excerpt {n_excerpt}" if len(passages) > 1 else "excerpt"
            chunk_id = _chunk_id_of(h)
            snip = frozen_snips.get(chunk_id) if chunk_id is not None else None
            link = ""
            if doi and snip:
                link = " " + _tex_url(f"https://doi.org/{doi}#:~:text={snip}")
            lines.append(
                f"\\emph{{{excerpt_label}: ``{_render_gap(passage, ctx, source=h)}''}}{link}"
            )
        # Per-edge chase *caveats* are scope notes, not validation issues —
        # a well-supported hub carries a dozen and they'd drown the real
        # flags below, so they stay out of the footnote.
        if edge.integrity and edge.integrity != "clean":
            issues.append(
                f"source \\textbf{{{_tex(edge.title)}}} flagged: {_tex(edge.integrity)}"
            )

    # Trust label (the ONE shared derivation both exporters read) — only a
    # non-clean label is an issue worth a line.
    if ctx.trust is not None:
        try:
            tstate = ctx.trust.resolve(pk)
        except Exception:  # pragma: no cover — store hiccup / malformed meta
            tstate = None
        if tstate is not None and tstate.label != "clean":
            text = (
                UNSUPPORTED_MARK_TEXT
                if tstate.label == "unsupported"
                else mark_text(tstate)
            )
            issues.append(_tex(text.strip("[]")))

    for miss in (getattr(hub_ref, "meta", None) or {}).get("citation_misses") or []:
        if isinstance(miss, dict) and miss.get("marker"):
            issues.append(
                f"citation miss: cited content not found at {_tex(str(miss['marker']))}"
            )
    for edge in getattr(evidence, "contradictors", None) or []:
        issues.append(f"disputed by \\textbf{{{_tex(edge.title or '?')}}}")

    body = f"Claim {_tex(label)} [{_publish_ladder_tex(state)}]: "
    body += f"``{statement}''"
    if lines:
        # One line per evidence entry / passage quote (a "; " run would
        # wall-of-text once full passages ride along).
        body += "\\\\ " + "\\\\ ".join(lines)
    if issues:
        body += "\\\\ \\emph{Issues:} " + "; ".join(issues)
    return f"\\footnote{{{body}}}\x02"  # \x02: adjacency sentinel, see _render_inline


def _tex_url_target(url: str) -> str:
    """``url`` percent-encoded and escaped for use as an ``\\href`` target
    inside a macro argument or a ``.bib`` field value (see :func:`_tex_url`)."""
    encoded = quote(url, safe="/:#?=&@~!*()',;-._")
    return (
        encoded.replace("%", "\\%")
        .replace("#", "\\#")
        .replace("~", "\\string~")
        .replace("_", "\\_")
        .replace("&", "\\&")
    )


def _tex_url(url: str, text: str | None = None) -> str:
    """A clickable, visibly-printed URL that survives being INSIDE another
    macro's argument (the hub footnote): ``\\href`` with ``#``/``%``
    escaped and ``~`` as ``\\string~`` in the target (hyperref re-reads
    them as the literal characters — a bare ``#`` already tokenised inside
    ``\\footnote{…}`` is a parameter token and a compile error), the
    visible text escaped as prose. Verified by compile: the PDF's link
    annotation carries the raw ``…#:~:text=…`` fragment.

    A DOI suffix is not a LaTeX-safe charset (``_``, ``&``, ``$``, ``^``
    and non-ASCII all occur in the wild): everything outside the URL's
    own unreserved/delimiter set is percent-encoded first, and the
    survivors TeX would still choke on inside a macro argument (``_``,
    ``&``) get the same backslash treatment as ``#``/``%`` — the escapes
    hyperref documents for a URL in a moving argument (``\\$`` is NOT one
    of them: it renders as ``\\protect\\textdollar``, hence the encoding).

    ``text`` overrides the visible link text (default: the URL itself) —
    the cite-link group's short ``doi`` / ``UL`` labels use this."""
    return (
        f"\\href{{{_tex_url_target(url)}}}{{{_tex(text if text is not None else url)}}}"
    )


def _chunk_id_of(handle: str) -> int | None:
    """The ``chunks.chunk_id`` a ``pc<id>`` grounding handle names, else
    ``None`` (a legacy ``slug~ord`` handle)."""
    parsed = handle_registry.parse(handle)
    if parsed is not None and parsed[0] == "paper" and parsed[1]:
        return int(parsed[2])
    return None


def _reading_order(handles: list[str], ctx: _Ctx) -> list[str]:
    """``handles`` sorted by their chunk's ``ord`` — the order the passages
    appear in the paper — so "excerpt 1" precedes "excerpt 2" on the page
    (gr345703 printed them in reverse edge order). A handle this host can't
    resolve keeps its incoming position, after the resolvable ones."""
    drafts = getattr(ctx.store, "drafts", None)
    fn = getattr(drafts, "universal_chunk", None)
    if not callable(fn) or len(handles) < 2:
        return list(handles)
    keyed: list[tuple[int, int, str]] = []
    for i, h in enumerate(handles):
        try:
            uc = fn(h) or {}
        except Exception:  # pragma: no cover — store hiccup / legacy handle
            uc = {}
        ordn = uc.get("ord")
        keyed.append(
            (0 if ordn is not None else 1, int(ordn) if ordn is not None else i, h)
        )
    return [h for _rank, _ord, h in sorted(keyed, key=lambda t: (t[0], t[1]))]


def _frozen_snips(pk: int, ctx: _Ctx) -> dict[int, str]:
    """``{chunk_id: searchSnip}`` off the hub's live ``nanopub_publish``
    row's frozen grounding payload — the URL-safe locator the signed
    artifact carries. Empty when there is no publish row, or its passages
    carry no snip. Same degrade policy as the other frozen-payload reads."""
    fn = getattr(ctx.store, "nanopub_publish_row", None)
    if not callable(fn):
        return {}
    try:
        row = fn(pk)
    except Exception:  # pragma: no cover — store hiccup
        return {}
    if row is None:
        return {}
    out: dict[int, str] = {}
    for p in (row.grounding or {}).get("passages") or []:
        chunk_id, snip = p.get("chunk_id"), p.get("snip")
        if chunk_id is not None and isinstance(snip, str) and snip.strip():
            out[int(chunk_id)] = snip.strip()
    return out


def _paper_dois(paper_ref_ids: set[int], ctx: _Ctx) -> dict[int, str]:
    """``{paper_ref_id: doi}`` for the supporters that have one — the same
    identifier read the bibliography uses (``identifiers_for_refs``), so
    the footnote's URL and the bib entry's ``doi`` field can't disagree.
    Empty on a fake store or a hiccup."""
    fn = getattr(ctx.store, "identifiers_for_refs", None)
    if not callable(fn) or not paper_ref_ids:
        return {}
    try:
        aliases = fn(sorted(paper_ref_ids)) or {}
    except Exception:  # pragma: no cover — store hiccup
        return {}
    return {
        int(rid): str(alias["doi"]).strip()
        for rid, alias in aliases.items()
        if isinstance(alias, dict) and alias.get("doi")
    }


def _hub_passage_text(handle: str, ctx: _Ctx) -> str:
    """The full text of a grounding chunk (``pc<id>``), whitespace-collapsed
    and passage-sanitized. Empty for a fake store, a legacy ``slug~ord``
    handle the universal resolver doesn't take, or a chunk this host doesn't
    hold.

    Sanitize: ingest sometimes wraps mangled table fragments in ``$…$``
    (``$\\begin{tabular}… & …$``), which the math passthrough would carry
    verbatim into the footnote and break the compile (alignment tabs outside
    a tabular). A quoted passage is for *reading*, so a math span carrying
    an environment, an alignment tab, or a line break is replaced with an
    ellipsis; ordinary inline math survives."""
    drafts = getattr(ctx.store, "drafts", None)
    fn = getattr(drafts, "universal_chunk", None)
    if not callable(fn):
        return ""
    try:
        uc = fn(handle)
    except Exception:  # pragma: no cover — store hiccup / legacy handle
        return ""
    text = " ".join(((uc or {}).get("text") or "").split())
    return _MATH.sub(
        lambda m: "…" if re.search(r"\\begin\b|&|\\\\", m.group(0)) else m.group(0),
        text,
    )


def _hub_paper_cite_key(paper_ref_id: int, ctx: _Ctx) -> str | None:
    """A supporter paper's bibliography key, registered on ``ctx.cited`` so
    the end bibliography carries the entry the footnote's ``[N]`` points at.
    ``None`` (no key, or a fake store without the method) drops the number,
    keeping the bold title line."""
    from precis.taproot.cite import bibliographic_key

    fn = getattr(ctx.store, "ref_cite_keys", None)
    if not callable(fn):
        return None
    try:
        aliases = fn(paper_ref_id)
        if not aliases:
            return None
        key = bibliographic_key(ctx.store, paper_ref_id, str(aliases[0]))
    except Exception:  # pragma: no cover — store hiccup
        return None
    key = ctx.doi_aliases.canonical(key)
    walker.register(ctx.cited, key)
    return key


#: A run of directly-adjacent ``\\cite{…}`` + link sentinel (no separator
#: between items) → one grouped ``\\cite{a,b}`` plus ONE link group so
#: biblatex prints a single ``[1, 2]`` bracket rather than ``[1][2]``. The
#: adjacency comes from folding a multi-key ``\\cite{a,b}`` through the
#: one-key-per-bracket grammar; cites the author spaced apart keep their
#: separator and are left alone. An SI mark joins the run as
#: ``\\cites{a}[SI]{b}``.
#: The grouping itself is :func:`walker.merge_adjacent`.
_CITE_MARKER = re.compile(r"\x01<(\d+)>\x01(?:\x06(\d+)\x06)?")
#: Leads the trust-mark text that follows a cite mark (see
#: :func:`_render_finding_cite`).
_TRUST_SENTINEL = "\x05"


def _merge_adjacent_cites(s: str, ctx: _Ctx) -> str:
    """Resolve the paragraph's cite sentinels: hand the walker the marks in
    order (each mark's TeX sits directly before its sentinel) and render the
    groups it returns, each with its link group."""
    items: list[str | walker.CiteGroup] = []
    last = 0
    for m in _CITE_MARKER.finditer(s):
        group = ctx._cite_marks[int(m.group(1))]
        if m.group(2) is not None:  # the text around this occurrence
            before, after = ctx._cite_contexts[int(m.group(2))]
            group = replace(group, before=before, after=after)
        items += [s[last : m.start() - len(_cite_tex(group))], group]
        last = m.end()
    items.append(s[last:])
    merged = walker.merge_adjacent(items)
    out: list[str] = []
    renderer = LatexRenderer(ctx)
    marks = walker.RepeatMarks(enabled=not ctx.repeat_cites)
    dropped = False  # the last mark was not printed: close the prose up
    prose = False  # out[-1] is prose, not a mark
    for i, item in enumerate(merged):
        if isinstance(item, str):
            text = item.removeprefix(_TRUST_SENTINEL)
            if dropped and prose:
                out[-1], text = walker.close_up_dropped(out[-1], text)
            dropped = False
            if prose:  # prose either side of a dropped mark is one string
                out[-1] += text
            else:
                out.append(text)
            prose = True
            continue
        nxt = merged[i + 1] if i + 1 < len(merged) else ""
        trusted = isinstance(nxt, str) and nxt.startswith(_TRUST_SENTINEL)
        if marks.admit(item, trusted=trusted):
            renderer.cite_group(out, item)
            dropped, prose = False, False
        else:
            dropped = True
    if dropped and prose:
        out[-1], _ = walker.close_up_dropped(out[-1], "")
    return "".join(out).replace(_TRUST_SENTINEL, "")


def _verbatim_spans(text: str) -> list[tuple[int, int]]:
    """``(start, end)`` offsets of the spans :func:`_render_gap` treats as
    verbatim — inline code, and math passing the same
    :func:`_math_braces_balanced` / :func:`_math_plausible` gate — so the
    reference scan can leave their interiors alone."""
    spans = [
        (m.start(), m.end())
        for m in _MATH.finditer(text)
        if _math_braces_balanced(m.group(0)) and _math_plausible(m.group(0))
    ]
    spans += [(m.start(), m.end()) for m in _MD_CODE.finditer(text)]
    return spans


def _iter_refs(
    text: str, pattern: re.Pattern[str] = _COMBINED
) -> Iterator[re.Match[str]]:
    """``_COMBINED`` matches restricted to prose: a bare ``pa<id>``-class
    token (the ``bcite`` arm) inside a verbatim span is code/math content,
    not a citation — matching it split `` `pa57151` `` at the handle,
    losing the ``\\texttt``/math render and minting a cite out of code
    (td607394). The ``rawcite`` arm (LaTeX-only, via ``_COMBINED_BODY``)
    gets the same guard: a pasted citation line inside a multi-line inline
    code span is code, not a cite. The bracket/sigil arms stay live
    everywhere — the same guard the web reader puts on its own bare-handle
    arm (``precis_web.linkify``). Shared with the docx exporter's inline
    walk, which passes no ``pattern`` and so keeps ``_COMBINED`` semantics
    (no ``rawcite`` arm)."""
    spans: list[tuple[int, int]] | None = None
    for m in pattern.finditer(text):
        bare = m.group("bcite") is not None
        if not bare and "rawcite" in m.re.groupindex:
            bare = m.group("rawcite") is not None
        if bare:
            if spans is None:
                spans = _verbatim_spans(text)
            if any(s <= m.start() < e for s, e in spans):
                continue
        yield m


def _render_inline(text: str, ctx: _Ctx) -> str:
    """Render a chunk's text: walk references (rendered as LaTeX markup),
    LaTeX-escape + markdownify the gaps between them. Single pass, mirrors
    the web linkifier so the two never diverge."""
    text = preprocess_draft_inline(text)
    source = ctx.cursor.dc or "export text"
    lint_export_glyphs(text, source, ctx.warned_glyphs, ctx.warnings)
    if ctx.audience is not None:
        from precis.export.audience import preserve_records

        text = preserve_records(text)
    text = strip_provenance_handles(
        text, title_for=lambda h: record_title(h, ctx.store)
    )
    pin_lint.warn_export(ctx, text)
    out: list[str] = []
    last = 0
    repeat = walker.RepeatGuard()  # last emitted cite mark, while only it separates us
    dropped_at: int | None = None  # out index of the gap before a dropped cite
    plain = ""  # source so far, a display link as its surface text
    for m in _iter_refs(text, _COMBINED_BODY):
        gap = text[last : m.start()]
        if dropped_at is not None and gap[:1] in walker.CLOSING_PUNCT:
            out[dropped_at] = walker.trim_before_dropped(out[dropped_at])
        dropped_at = None
        out.append(_render_gap(gap, ctx, preceding=plain, source=source))
        context = walker.mark_context(plain + gap, text[m.end() :])
        plain += gap + (m.group("disp") or m.group(0))
        ctx.dropped_cite = False
        ref = _render_reference(m, ctx)
        if ctx.dropped_cite:
            dropped_at = len(out) - 1
            ctx.dropped_cite = False
        # Consecutive marks resolving to the same cite (``[fi1][fi2]`` both
        # → one paper) collapse to one cite + one link run.
        if not repeat.admit(ref, gap=gap, is_cite=ref.startswith("\\cite")):
            ref = ""
        if "\x01<" in ref:
            # Tag each mark's sentinel with the text around this occurrence
            # (a sentinel is shared by equal marks): the repeat rule reads it.
            ctx._cite_contexts.append(context)
            tag = f"\x06{len(ctx._cite_contexts) - 1}\x06"
            ref = _CITE_MARKER.sub(r"\g<0>" + tag, ref)
        out.append(ref)
        last = m.end()
    tail = text[last:]
    if dropped_at is not None and tail[:1] in walker.CLOSING_PUNCT:
        out[dropped_at] = walker.trim_before_dropped(out[dropped_at])
    out.append(_render_gap(tail, ctx, preceding=plain, source=source))
    s = _merge_adjacent_cites("".join(out), ctx)
    # Directly-adjacent footnote markers print as one number ("23" for 2
    # then 3). Each emitted footnote carries a trailing \x02 sentinel; a
    # sentinel touching the next \footnote marks true adjacency (anything
    # in between — even a space — breaks the pair), and gets a
    # superscript-comma separator. Renderer-side because footmisc's
    # [multiple] stays inert under this preamble's hyperref.
    s = s.replace("\x02\\footnote{", "\\textsuperscript{,}\\footnote{")
    return _polish_xrefs(s.replace("\x02", ""), frozenset(ctx.page_xrefs))


#: ``\begin{longtable}`` refsteps ``table`` itself, under whichever name
#: the vintage uses — ``\refstepcounter{table}`` hard-coded in longtable
#: 4.14–4.17 (rewritten by hyperref's ``\LT@array`` patch to
#: ``\H@refstepcounter``) and ``\@kernel@refstepcounter{\LTcaptype}``
#: since 4.18 — on top of the explicit ``\refstepcounter`` a numbered
#: table's lead-in already emits (gr592852), double-stepping to Table 1,
#: 3, …. Wrap every generated longtable in a group that gobbles all three
#: stepper names so the renderer's is the only ``table`` step on any
#: longtable/hyperref vintage; an unnumbered longtable (data supplement)
#: then consumes no number either. ``\MakeLinkTarget`` and
#: ``\hyper@makecurrent`` go too: the head target would otherwise
#: re-create the same ``table.N`` destination the lead-in's refstep just
#: made (a duplicate-destination warning) — ``\@currentHref`` gets a
#: per-table-unique ``lt.<n>`` instead so the anchor stays unique and a
#: label following the table keeps pointing at its lead-in once
#: ``\endgroup`` restores ``\@currentHref``. ``\let`` on
#: possibly-undefined macros is safe (older vintages never call them),
#: and nothing inside these longtables — header, cells,
#: ``\endhead``/``\endlastfoot`` templates — legitimately refsteps or
#: needs an anchor: no ``\caption`` is ever emitted.
_LT_COUNTER_GUARD_OPEN = [
    "\\begingroup\\makeatletter",
    "\\let\\refstepcounter\\@gobble \\let\\H@refstepcounter\\@gobble"
    " \\let\\@kernel@refstepcounter\\@gobble",
    "\\let\\MakeLinkTarget\\@gobble \\let\\hyper@makecurrent\\@gobble"
    " \\def\\@currentHref{lt.\\thetable}",
    "\\makeatother",
]
_LT_COUNTER_GUARD_CLOSE = ["\\endgroup"]


def _render_table(chunk: Any, ctx: _Ctx, label: str) -> list[str]:
    """Render a ``chunk_kind='table'`` chunk as a ``longtable`` — page-breaking, booktabs-ruled, equal-width ``p{}`` columns so long
    cells wrap and the table never overflows the text width. Cells go through
    the same inline grammar as prose (citations / math / abbreviations
    resolve in-cell). Falls back to a plain paragraph if no table is
    recoverable. Auto-numbered like a figure: a bold ``Table N: legend``
    lead-in line above the rules (gr592852)."""
    from precis.utils.table_data import table_payload

    payload = table_payload(getattr(chunk, "meta", None), chunk.text)
    if payload is None:
        # No grid recoverable → prose. Still step the table counter so the
        # number the xref pre-pass assigned stays true and a ``[dc<id>]``
        # cross-ref resolves to it (gr592852).
        pre = "" if ctx.poster else "\\refstepcounter{table}"
        return [f"{pre}{_render_inline(chunk.text or '', ctx)}{label}"]
    header, rows, caption = payload["header"], payload["rows"], payload["caption"]
    n = max(1, len(header))
    width = f"\\dimexpr(\\linewidth-\\tabcolsep*{2 * n})/{n}\\relax"
    colspec = "".join(
        f">{{\\raggedright\\arraybackslash}}p{{{width}}}" for _ in range(n)
    )
    out: list[str] = []
    if ctx.poster:
        # Poster tables number nothing, like poster figures — but the
        # ``\label`` anchor stays so a ``[dc<id>]`` cross-ref still
        # resolves instead of dangling (gr592852).
        if caption:
            out.append(
                f"\\noindent\\textbf{{{_render_inline(caption, ctx)}}}\\par\\nopagebreak"
            )
        out.append(label)
    else:
        # Auto-numbered like a figure (gr592852): ``\refstepcounter{table}``
        # binds ``\label`` to the table counter so a ``[dc<id>]`` cross-ref
        # prints "table N" via cleveref; the bold lead-in carries the
        # number, with the caption when the chunk has one. The ONE step:
        # the ``_LT_COUNTER_GUARD`` wrapper gobbles ``\begin{longtable}``'s
        # own counter refstep, so the environment can't double-step
        # ``table`` into Table 1, 3, … (td595579).
        caption_tex = _render_inline(caption, ctx) if caption else ""
        out.append(
            f"\\noindent\\refstepcounter{{table}}{label}"
            f"\\textbf{{Table \\thetable{f': {caption_tex}' if caption_tex else ''}}}"
            "\\par\\nopagebreak"
        )
    rendered_header = " & ".join(_render_inline(h, ctx) for h in header) + r" \\"
    rendered_rows: list[str] = []
    for row in rows:
        cells = [_render_inline(row[j], ctx) if j < len(row) else "" for j in range(n)]
        line = " & ".join(cells)
        if line.startswith("["):
            # A leading literal ``[`` would parse as the PREVIOUS row's
            # ``\\[…]`` optional vertical-space argument ("Illegal unit of
            # measure" — nano-computer's ``[2] Rotaxane…`` citation-marker
            # cell). Brace-protect it.
            line = "{[}" + line[1:]
        rendered_rows.append(line + r" \\")
    if ctx.poster:
        # longtable errors inside the column minipage — a plain tabular
        # (poster tables are small; they never need to page-break).
        out.append("\\begin{center}")
        out.append(f"\\begin{{tabular}}{{{colspec}}}")
        out.append("\\toprule")
        out.append(rendered_header)
        out.append("\\midrule")
        out.extend(rendered_rows)
        out.append("\\bottomrule")
        out.append("\\end{tabular}")
        out.append("\\end{center}")
        out.append(label)
        return out
    out += _LT_COUNTER_GUARD_OPEN
    out.append(f"\\begin{{longtable}}{{{colspec}}}")
    out.append("\\toprule")
    out.append(rendered_header)
    out.append("\\midrule\\endhead")
    out.append("\\bottomrule\\endlastfoot")
    out.extend(rendered_rows)
    out.append("\\end{longtable}")
    out += _LT_COUNTER_GUARD_CLOSE
    return out


#: chunk depth → sectioning command. Deeper than subsubsection collapses
#: to a run-in paragraph heading.
_SECTION_CMD = ["section", "subsection", "subsubsection", "paragraph"]

#: Back-matter and title-heading structure is the walker's
#: (:mod:`precis.export.walker`); these names stay for existing callers.
_BACK_MATTER_HEADINGS = walker.BACK_MATTER_HEADINGS
_is_back_matter_heading = walker.is_back_matter_heading
_title_heading_dc = walker.title_heading_dc
_back_matter_handles = walker.back_matter_handles


def render_body(
    store: Store,
    ref: Any,
    *,
    doc_type: str = "",
    footnote_refs: bool = False,
    doi_links: bool = True,
    library_links: bool = True,
    withheld_figures: frozenset[str] = frozenset(),
    audience: str = "dev",
    repeat_cites: bool = False,
) -> RenderResult:
    """Render the whole draft body to LaTeX (no preamble/title chrome).

    ``doc_type='patent'`` renders prior-art references in-text (no
    ``\\cite`` / no bibliography) — see `me690333`.

    ``footnote_refs=True`` (reMarkable send-to-tablet mode) turns every source
    citation into a self-contained numbered ``\\footnote`` — human cite +
    bibliography number + the referenced chunk excerpt — so the draft reads
    offline without a round-trip to the reference list. The end bibliography
    is still built (the footnote's ``[N]`` matches it).

    ``doi_links=False`` / ``library_links=False`` independently turn off the
    external links normal mode otherwise puts on each ``[n]`` (the link
    itself rides on the bib entry, :func:`build_bib`) — no effect in
    patent/footnote mode, which never emit ``\\cite`` at all.

    ``repeat_cites=True`` prints every cite mark; by default a mark naming
    the same references as the previous one in its paragraph (list item,
    caption, table cell) is dropped (:class:`walker.RepeatMarks`)."""
    from precis.export._ref_cache import RefLookupMemo
    from precis.export.audience import for_export, guard_audience

    guard_audience(store, ref, audience)
    if audience == "external":
        library_links = False

    chunks = store.drafts.reading_order(ref.id)
    # ``create_draft`` seeds every draft with a depth-0 heading carrying the
    # title; ``\maketitle`` already prints it, so rendering that chunk too
    # made every paper open with "1 <Title>" and number its sections 1.x.
    # Skip it (keeping its label for cross-refs) and lift the rest one
    # level so the real sections number from 1.
    title_dc = _title_heading_dc(chunks, getattr(ref, "title", None))
    back_matter = _back_matter_handles(chunks, title_dc)
    # Lift only when the body is nested UNDER the title chunk; a draft whose
    # sections sit beside it at depth 0 already numbers from 1.
    shift = walker.depth_shift(chunks, title_dc)

    def depth_of(c: Any) -> int:
        return max(0, int(c.depth) - shift)

    abbrevs: dict[str, str] = store.drafts.defined_abbrevs(ref.id)
    from precis.config import load_config

    cfg = load_config()
    ctx = _Ctx(
        keymap=_acronym_keymap(abbrevs),
        abbrevs=abbrevs,
        known_handles={c.dc for c in chunks},
        # Per-render memo (gr493192): each ``[n]`` marker re-resolves its
        # cite slug, so an unmemoised walk re-reads the same handful of
        # refs thousands of times. Standalone callers (the retraction
        # walk, source collection) get the same collapse as export_docx.
        store=RefLookupMemo(store),
        audience=for_export(store, audience, chunks=chunks),
        legacy_to_dc=walker.legacy_map(chunks),
        doc_type=doc_type,
        footnote_refs=footnote_refs,
        doi_links=doi_links,
        library_links=library_links,
        library_label=cfg.library_label,
        library_search_url=cfg.library_search_url,
        withheld_figures=withheld_figures,
        repeat_cites=repeat_cites,
        paragraph_handles=walker.named_headings(chunks, depth_of, back_matter),
        xref_pass=walker.number_xrefs(
            chunks, getattr(ref, "title", None), equation_of=_standalone_equation
        ),
    )
    # Export-level advisories (gr592892: unset PRECIS_WEB_BASE_URL →
    # every dev record-handle link is path-only).
    ctx.warnings.extend(ctx.audience.warnings)
    for chunk in chunks:
        lint_export_glyphs(
            preprocess_draft_inline(chunk.text or ""),
            chunk.dc,
            ctx.warned_glyphs,
            ctx.warnings,
        )
    title_tex = _render_document_title(ref, ctx)
    lines = _render_chunk_lines(
        chunks, ctx, depth_of=depth_of, title_dc=title_dc, back_matter=back_matter
    )
    ctx.warnings.extend(ctx.doi_aliases.same_work_warnings())
    return RenderResult(
        body="\n".join(lines).strip() + "\n",
        supplement=ctx.audience.entries,
        title_tex=title_tex,
        cited_slugs=ctx.cited,
        acronyms=abbrevs,
        acronym_keys=ctx.keymap,
        warnings=ctx.warnings,
        figures=ctx.figures,
        trust=ctx.trust,
        data_package=ctx.data_package,
        claim_cites=ctx.claim_cites,
        has_ai_contributions=walker.has_ai_contributions(
            chunks, getattr(ref, "title", None)
        ),
    )


def _render_document_title(ref: Any, ctx: _Ctx, *, thanks: bool = True) -> str | None:
    """Render record references in the title before body numbering begins."""
    from precis.export.audience import has_record_handles

    title = (
        getattr(ref, "title", None) or getattr(ref, "slug", None) or "Untitled"
    ).split("\n", 1)[0]
    if not has_record_handles(title, ctx.store):
        return None
    ctx.in_heading = True
    try:
        rendered = _render_inline(title, ctx)
    finally:
        ctx.in_heading = False
    return rendered.replace(r"\footnote{", r"\thanks{") if thanks else rendered


def _render_chunk_lines(
    chunks: list[Any],
    ctx: _Ctx,
    *,
    depth_of: Any,
    title_dc: str | None,
    back_matter: frozenset[str],
) -> list[str]:
    """The per-chunk emit loop shared by :func:`render_body` and the
    poster assembler — the poster path calls it once per section (its
    top-level headings are consumed as ``block`` titles, never emitted
    here), so the two exports can't drift on inline/table/figure rules.

    ``ctx.poster`` switches the three emitters that are invalid inside a
    poster column minipage: nested ``heading`` → a bold run-in line,
    ``figure`` → a centred non-float, ``table`` → ``tabular`` (not
    ``longtable``). The walk and every decision in it are the walker's
    (:func:`walker.walk_body`); :class:`LatexRenderer` formats."""
    lines: list[str] = []

    def flush_notes(_n: int) -> None:
        lines.extend(_flush_supplement_notes(ctx))

    walker.walk_body(
        chunks,
        LatexRenderer(ctx),
        lines,
        title_dc=title_dc,
        depth_of=depth_of,
        back_matter=back_matter,
        equation_of=_standalone_equation,
        on_chunk=flush_notes,
        cursor=ctx.cursor,
    )
    lines.extend(_flush_supplement_notes(ctx))
    return lines


def _flush_supplement_notes(ctx: _Ctx) -> list[str]:
    """Place moving-argument notes after their chunk, preserving each marker."""
    count = len(ctx.supplement_notes)
    lines = [
        f"\\footnotetext[\\numexpr\\value{{footnote}}-{count - i - 1}\\relax]{{{note}}}"
        for i, note in enumerate(ctx.supplement_notes)
    ]
    ctx.supplement_notes.clear()
    return lines


def _render_moving_arg(text: str, ctx: _Ctx, *, heading: bool = False) -> str:
    """Render prose destined for a *moving argument* (``\\caption`` /
    ``\\section``): footnote mode is suppressed for the span — a
    ``\\footnote`` there doesn't render (floats) or breaks outright under
    hyperref — so a cite stays a plain ``\\cite`` whose [N] still resolves
    in the end bibliography. ``heading``: abbreviations print bare and are
    not defined there (:attr:`_Ctx.in_heading`)."""
    footnotes, ctx.footnote_refs, ctx.in_heading = ctx.footnote_refs, False, heading
    moving, ctx.moving_arg = ctx.moving_arg, True
    try:
        return _render_inline(text, ctx)
    finally:
        ctx.footnote_refs, ctx.in_heading = footnotes, False
        ctx.moving_arg = moving


def _render_figure(c: Any, ctx: _Ctx, label: str) -> list[str]:
    """Render a ``chunk_kind='figure'`` chunk as a LaTeX ``figure`` float. The image asset is resolved to bytes+ext and recorded
    on ``ctx.figures`` for the caller to write under ``pics/``; the caption is
    the chunk text. An asset-less figure (should be caught by the clearance
    gate first) emits a visible placeholder + a warning rather than vanishing."""
    from precis.utils.figure_source import figure_export_asset

    caption = _render_moving_arg(c.text or "", ctx)
    if c.dc in ctx.withheld_figures:
        perm = ((c.meta or {}).get("figure") or {}).get("permission") or {}
        who = ", ".join(
            _latex_escape(str(perm.get(k)))
            for k in ("publisher", "source_paper")
            if perm.get(k)
        )
        ctx.warnings.append(
            f"figure {c.dc} withheld (third-party image, permission not granted)"
            " — placeholder used"
        )
        box = "\\emph{Figure withheld pending permission}"
        if who:
            box += f"\\\\ {who}"
        if ctx.poster:
            return [
                "\\begin{center}",
                f"\\fbox{{\\parbox{{0.9\\linewidth}}{{\\centering{box}}}}}",
                f"\\par{{\\footnotesize {caption}}}{label}",
                "\\end{center}",
            ]
        return [
            "\\begin{figure}[htbp]",
            "\\centering",
            f"\\fbox{{\\parbox{{0.9\\linewidth}}{{\\centering{box}}}}}",
            f"\\caption{{{caption}}}{label}",
            "\\end{figure}",
        ]
    from precis.render.figure import ensure_rendered

    render_err = ensure_rendered(ctx.store, c)
    asset = None if render_err else figure_export_asset(ctx.store, c)
    if asset is None:
        ctx.warnings.append(
            f"figure {c.dc}: {render_err} — placeholder used"
            if render_err
            else f"figure {c.dc} has no exportable image — placeholder used"
        )
        pending = "\\fbox{\\emph{[figure image pending]}}"
        if ctx.poster:
            return [
                "\\begin{center}",
                pending,
                f"\\par{{\\footnotesize {caption}}}{label}",
                "\\end{center}",
            ]
        return [
            "\\begin{figure}[htbp]",
            "\\centering",
            pending,
            f"\\caption{{{caption}}}{label}",
            "\\end{figure}",
        ]
    data, ext = asset
    relpath = f"pics/{c.dc}.{ext}"
    ctx.figures.append((relpath, data))
    snapshot = collect_entry(c)
    if snapshot is not None:
        for problem in verify_snapshot(snapshot):
            ctx.warnings.append(
                f"figure {c.dc}: {problem} — the data package carries a "
                "computed source the export cannot re-check"
            )
        ctx.data_package.append(
            DataPackageFigure(label=c.dc, caption=c.text or "", snapshot=snapshot)
        )
    if ctx.poster:
        # No floats inside the column minipage — centred include + a
        # footnote-size caption line instead.
        return [
            "\\begin{center}",
            f"\\includegraphics[width=\\linewidth,height=0.30\\textheight,"
            f"keepaspectratio]{{{relpath}}}",
            f"\\par{{\\footnotesize {caption}}}{label}",
            "\\end{center}",
        ]
    return [
        "\\begin{figure}[htbp]",
        "\\centering",
        f"\\includegraphics[width=\\linewidth,height=0.42\\textheight,"
        f"keepaspectratio]{{{relpath}}}",
        f"\\caption{{{caption}}}{label}",
        "\\end{figure}",
    ]


def build_acronyms(
    abbrevs: dict[str, str], keymap: dict[str, str] | None = None
) -> str:
    """``\\newacronym`` lines for every defined abbreviation, keyed by the
    same collision-resolved map the body's ``\\gls`` calls use (so every
    ``\\gls{key}`` has exactly one matching definition). A long form whose
    plural is not ``+s`` (``spectroscopy``, ``density of states``) gets an
    explicit ``longplural``, the plural the docx exporter prints."""
    keymap = keymap or _acronym_keymap(abbrevs)
    lines = []
    for short, long in sorted(abbrevs.items()):
        plural = _abbrev.plural_long(long.strip())
        opt = (
            ""
            if plural == long.strip() + "s"
            else f"[longplural={{{_encode_unicode(_latex_escape(plural))}}}]"
        )
        lines.append(
            f"\\newacronym{opt}{{{keymap[short]}}}{{{_latex_escape(short)}}}"
            f"{{{_encode_unicode(_latex_escape(long))}}}"
        )
    return "\n".join(lines)


#: Unicode space separators (Zs) → plain space, zero-widths → dropped, in
#: BibTeX author names. A thin space in a corpus name ("Ryder, Matthew R.")
#: otherwise reaches ``_encode_unicode`` and becomes ``\,`` — biber's NAME
#: parser (unlike an ordinary field) mangles ``Matthew\,R.`` into
#: ``suffix={Matthew\}``, whose trailing backslash escapes the ``.bbl``'s
#: closing brace and runaways the whole compile ("Paragraph ended before
#: \name was complete" — the nano-computer send).
_NAME_UNISPACE = re.compile("[   -   　]")
_NAME_ZEROWIDTH = re.compile("[​-‍⁠﻿]")


def _bibtex_authors(authors: list[dict[str, Any]] | None) -> str:
    """A BibTeX ``author = {A and B and …}`` value from the ref's authors
    list (each ``{name|family|given}``). Empty when unknown.

    Each name is space-normalized (see ``_NAME_UNISPACE``) and
    LaTeX-escaped: corpus metadata carries extraction garbage (a trailing
    ``\\`` on ref 258's "DIFFUSION MODELS\\", ``&``/``#`` in others) that
    biber copies verbatim into the ``.bbl``, where a stray backslash eats a
    closing brace and the unclosed ``\\name`` group runaways. Titles were
    already escaped; authors were the one raw path into the ``.bib``."""
    if not authors:
        return ""
    names = []
    for a in authors:
        name = a.get("name") or " ".join(
            x for x in (a.get("given"), a.get("family")) if x
        )
        if name:
            name = _NAME_ZEROWIDTH.sub("", _NAME_UNISPACE.sub(" ", name))
            names.append(_latex_escape(name))
    return " and ".join(names)


# A cited handle resolves to one of these citeable kinds (checked in order),
# each with its BibTeX entry type. Datasheets are citeable evidence
# (``corpus_role='evidence'``) so they can land in the cited set alongside
# papers / patents — a ``@manual`` entry (BibTeX's technical-manual type) is
# the natural home for a datasheet: it carries ``organization`` (the vendor)
# and ``howpublished`` (the sub-type) instead of degrading to a bare stub.
_CITE_ENTRY_TYPES = (
    ("paper", "article"),
    ("patent", "patent"),
    ("datasheet", "manual"),
)

# Human labels for the ``meta.subtype`` sub-genre of a datasheet — surfaced in
# the bibliography (``howpublished``) + the reader badge + the docx reference
# line so a cited app-note reads as an app-note, not a bare "Datasheet".
DATASHEET_SUBTYPE_LABELS = {
    "datasheet": "Datasheet",
    "app-note": "Application note",
    "errata": "Errata",
    "reference-manual": "Reference manual",
}


# Crossref ``type`` (stored as ``meta.entry_type``) -> biblatex entry type for a
# paper. Missing / unrecognised types fall back to ``article``. The DataCite
# record types share the same meta key (doi_registry writes
# ``entry_type='software'``/``'dataset'`` alongside ``meta.record_type``, and
# records minted before record_type existed may carry the entry_type alone) —
# they map to themselves so a legacy Zenodo software record still exports
# ``@software`` / an EndNote Computer Program instead of falling through to
# ``article`` (gr725252).
_CROSSREF_BIBLATEX = {
    "book": "book",
    "monograph": "book",
    "edited-book": "book",
    "reference-book": "book",
    "book-chapter": "incollection",
    "book-section": "incollection",
    "book-part": "incollection",
    "proceedings-article": "inproceedings",
    "report": "report",
    "dissertation": "thesis",
    "posted-content": "online",
    "software": "software",
    "dataset": "dataset",
}


def paper_bib_type(meta: dict[str, Any] | None) -> str:
    """The biblatex entry type for a paper ref's ``meta.entry_type``."""
    et = str((meta or {}).get("entry_type") or "").strip().lower()
    return _CROSSREF_BIBLATEX.get(et, "article")


#: biblatex styles whose drivers do not carry the record types
#: (``@software`` / ``@dataset``) — a typed record under one degrades to
#: ``@misc`` plus a ``note`` naming its genre. Empty today: every
#: :data:`_BIB_STYLES` member rides a biblatex base that defines both.
_STYLES_WITHOUT_RECORD_TYPES: frozenset[str] = frozenset()


def record_bib_type(meta: dict[str, Any] | None, bib_style: str | None = None) -> str:
    """The biblatex entry type for a whole-record cite (``meta.record_type``
    in :data:`precis.utils.record_cite.RECORD_TYPES`, gr514384) —
    ``'software'`` or ``'dataset'`` — or ``''`` for an untyped ref, whose
    type keeps coming from :func:`paper_bib_type`. A ``bib_style`` whose
    drivers lack the record types downgrades to ``'misc'``; the caller
    adds a ``note`` label so the rendered entry still names the genre."""
    rt = record_type_of(meta)
    if not rt:
        return ""
    return "misc" if bib_style in _STYLES_WITHOUT_RECORD_TYPES else rt


def datasheet_pub_label(meta: dict[str, Any] | None) -> str:
    """The human sub-type label for a datasheet ref's ``meta`` (default
    ``"Datasheet"``). Shared by the LaTeX bib, the docx reference line, and
    the web reader badge so all three agree on the genre string."""
    sub = str((meta or {}).get("subtype") or "datasheet")
    return DATASHEET_SUBTYPE_LABELS.get(sub, "Datasheet")


#: Preamble line (injected only when a cite-link switch is on) that makes a
#: citation's ``[n]`` one external link: biblatex wraps each cited number in
#: ``\\bibhyperref`` (an internal jump to the bibliography entry); an entry
#: carrying ``userb`` (:func:`build_bib`) swaps that for an ``\\href`` to
#: the field's URL instead — never nested inside the internal link. An entry
#: without ``userb`` keeps the internal jump.
_CITE_LINK_PREAMBLE = (
    "\\DeclareFieldFormat{bibhyperref}"
    "{\\iffieldundef{userb}{\\bibhyperref{#1}}{\\href{\\thefield{userb}}{#1}}}"
)


def build_bib(
    store: RefLookupStore,
    slugs: list[str],
    warnings: list[str],
    *,
    doi_links: bool = False,
    library_links: bool = False,
    library_label: str = "",
    library_search_url: str = "",
    bib_style: str = _BIB_STYLE_DEFAULT,
) -> str:
    """Generate ``refs.bib`` from the cited source refs. Resolves each
    slug to its paper / patent / datasheet ref, pulling
    title / authors / year / DOI / arXiv. A slug with no matching source
    gets a stub entry + a warning so the document still compiles.

    With ``doi_links`` / ``library_links`` a paper that resolves to a DOI
    or arXiv id also gets ``userb`` (the URL its in-text ``[n]`` links to:
    the DOI link, else the library link — read by
    :data:`_CITE_LINK_PREAMBLE`) and, for the library link, an ``addendum``
    printing it as ``library_label`` beside the entry's own DOI. Both
    switches off (the default) leaves the entries byte-identical."""
    entries: list[str] = []
    ref_by_slug: dict[str, Any] = {}
    entry_type_by_slug: dict[str, str] = {}
    ids: list[int] = []
    for slug in slugs:
        # A cited handle resolves to a paper, a patent, or a datasheet (all
        # citeable); a finding has already been mapped to its primary cite_key
        # (a paper) or its pub_id placeholder upstream, so it lands here as a
        # paper slug or a stub.
        pref = None
        entry_type = "misc"
        for kind, etype in _CITE_ENTRY_TYPES:
            pref = store.get_ref(kind=kind, id=slug)
            if pref is not None:
                # A typed whole-record cite (gr514384) takes its genre
                # entry type over the Crossref entry_type mapping.
                entry_type = (
                    record_bib_type(pref.meta, bib_style) or paper_bib_type(pref.meta)
                    if kind == "paper"
                    else etype
                )
                break
        if pref is None:
            warnings.append(f"cite {slug!r}: no source in corpus — stub bib entry")
            entries.append(
                f"@misc{{{slug},\n  title = {{[missing source {slug}]}},\n"
                "  note = {Auto-stub by precis export; cited slug not in corpus.},\n}"
            )
            continue
        ref_by_slug[slug] = pref
        entry_type_by_slug[slug] = entry_type
        ids.append(pref.id)
    aliases = store.identifiers_for_refs(ids) if ids else {}
    marks = RetractionMarks()
    for slug, pref in ref_by_slug.items():
        title = (pref.title or slug) + marks.reference_label(store, pref)
        fields = [f"  title = {{{_bib_text(title, protect=True)}}}"]
        authors = _encode_unicode(_bibtex_authors(pref.authors))
        pmeta = pref.meta or {}
        editors = _encode_unicode(_bibtex_authors(pmeta.get("editors")))
        # Crossref's editor fallback stores editors as the authors too: when
        # the two lists render identically, emit ``editor`` only (an
        # ``author`` equal to the editors would misattribute the book).
        if authors and authors == editors:
            authors = ""
        if authors:
            fields.append(f"  author = {{{authors}}}")
        if editors and entry_type_by_slug[slug] in ("book", "incollection"):
            fields.append(f"  editor = {{{editors}}}")
        if pref.year:
            fields.append(f"  year = {{{pref.year}}}")
        alias = aliases.get(pref.id, {})
        if alias.get("doi"):
            fields.append(f"  doi = {{{alias['doi']}}}")
        if alias.get("arxiv"):
            fields.append(
                f"  eprint = {{{alias['arxiv']}}},\n  archiveprefix = {{arXiv}}"
            )
        if doi_links or library_links:
            identifier = (
                str(alias["doi"]).strip()
                if alias.get("doi")
                else f"arxiv:{str(alias['arxiv']).strip()}"
                if alias.get("arxiv")
                else ""
            )
            doi_link, lib_link = _cite_urls(
                identifier,
                doi_links=doi_links,
                library_links=library_links,
                search_url=library_search_url,
            )
            if doi_link or lib_link:
                fields.append(f"  userb = {{{_tex_url_target(doi_link or lib_link)}}}")
            if lib_link:
                fields.append(f"  addendum = {{{_tex_url(lib_link, library_label)}}}")
        entry_type = entry_type_by_slug[slug]
        record_rt = record_type_of(pref.meta) if pref.kind == "paper" else ""
        if record_rt or entry_type in ("software", "dataset"):
            # Whole-record cite (gr514384): genre fields — version /
            # publisher / doi / url — and never a journaltitle. The
            # entry_type-only condition covers a legacy DataCite record
            # typed before ``record_type`` existed (gr725252). Under a
            # style lacking the record types (the @misc downgrade in
            # ``record_bib_type``) a ``note`` carries the genre label.
            meta = pref.meta or {}
            version = str(meta.get("version") or "").strip()
            if version:
                fields.append(f"  version = {{{_bib_text(version)}}}")
            publisher = str(meta.get("publisher") or "").strip()
            if publisher:
                fields.append(f"  publisher = {{{_bib_text(publisher)}}}")
            url = str(meta.get("url") or "").strip() or (
                f"https://doi.org/{alias['doi']}" if alias.get("doi") else ""
            )
            if url:
                fields.append(f"  url = {{{_tex(url)}}}")
            if entry_type == "misc":
                fields.append(f"  note = {{{record_rt.capitalize()}}}")
        if entry_type == "article":
            # A paper: venue/journal (+ volume/number/pages, once an
            # enricher starts filling them) from meta — matches the
            # docx exporter's precedence (docx.py's ``_cite_endnote``
            # source dict) so both renderers agree on the venue string.
            meta = pref.meta or {}
            journal = str(
                meta.get("journal")
                or meta.get("venue")
                or meta.get("container_title")
                or ""
            ).strip()
            if journal:
                fields.append(f"  journaltitle = {{{_bib_text(journal)}}}")
            else:
                # biblatex renders a venue-less @article as "In: (YYYY)";
                # @misc prints just author/title/year.
                entry_type = "misc"
            for bib_key, meta_key in (
                ("volume", "volume"),
                ("number", "number"),
                ("pages", "pages"),
            ):
                value = str(meta.get(meta_key) or "").strip()
                if value:
                    fields.append(f"  {bib_key} = {{{_tex(value)}}}")
        if entry_type in ("book", "incollection", "inproceedings"):
            meta = pref.meta or {}
            if entry_type != "book":
                booktitle = str(
                    meta.get("container_title") or meta.get("journal") or ""
                ).strip()
                if booktitle:
                    fields.append(f"  booktitle = {{{_bib_text(booktitle)}}}")
            for bib_key, meta_key in (
                ("publisher", "publisher"),
                ("pages", "pages"),
                ("isbn", "isbn"),
                ("series", "series"),
            ):
                if bib_key == "pages" and entry_type == "book":
                    continue
                if bib_key in ("isbn", "series") and entry_type == "inproceedings":
                    continue
                value = str(meta.get(meta_key) or "").strip()
                if value:
                    fields.append(f"  {bib_key} = {{{_bib_text(value)}}}")
        if entry_type in ("report", "thesis", "online"):
            meta = pref.meta or {}
            inst = str(meta.get("institution") or meta.get("publisher") or "").strip()
            if inst:
                fields.append(f"  institution = {{{_bib_text(inst)}}}")
            url = str(meta.get("url") or "").strip()
            if url:
                fields.append(f"  url = {{{_tex(url)}}}")
        if entry_type == "manual":
            # A datasheet: vendor → @manual organization, sub-type → the
            # howpublished genre label, and the documented part (if recorded
            # in meta) as a note. All optional — absent fields just drop.
            meta = pref.meta or {}
            vendor = str(meta.get("vendor") or "").strip()
            if vendor:
                fields.append(f"  organization = {{{_tex(vendor)}}}")
            fields.append(f"  howpublished = {{{datasheet_pub_label(meta)}}}")
            part = str(meta.get("part_lcsc") or "").strip()
            if part:
                fields.append(f"  note = {{Part {_tex(part)}}}")
        entries.append(f"@{entry_type}{{{slug},\n" + ",\n".join(fields) + ",\n}")
    return "\n\n".join(entries) + ("\n" if entries else "")


def _template_text(name: str) -> str:
    """A checked-in export template file, read from package data."""
    return (
        resources.files("precis.data.templates.draft")
        .joinpath(name)
        .read_text(encoding="utf-8")
    )


def resolve_bib_style(requested: str | None) -> tuple[str, str | None]:
    """Map a requested biblatex style onto :data:`_BIB_STYLES`.

    Returns ``(canonical_style, warning)``. ``None`` / blank → the default,
    no warning. An unknown value → the default plus a warning naming the
    supported set."""
    want = (requested or "").strip()
    if not want:
        return _BIB_STYLE_DEFAULT, None
    hit = _BIB_STYLES.get(want.lower())
    if hit is not None:
        return hit, None
    return _BIB_STYLE_DEFAULT, (
        f"bib style {want!r} not supported; using {_BIB_STYLE_DEFAULT}; "
        f"supported: {', '.join(_BIB_STYLES)}"
    )


def _preamble_text(bib_style: str = _BIB_STYLE_DEFAULT) -> str:
    """The checked-in preamble with the biblatex ``style=`` token swapped for
    ``bib_style`` (only ever a canonical :data:`_BIB_STYLES` value — anything
    else falls back to the default). The default leaves the text byte-identical."""
    text = _template_text("preamble.tex")
    style = bib_style if bib_style in _BIB_STYLES.values() else _BIB_STYLE_DEFAULT
    if style == _BIB_STYLE_DEFAULT:
        return text
    return text.replace(_BIB_STYLE_TOKEN, f"style={style}", 1)


def _tex(text: str) -> str:
    """Escape + unicode-encode a run of plain prose for LaTeX."""
    return _encode_unicode(_latex_escape(text))


_BIB_TAG = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9]*)\b[^>]*>")
_BIB_TAG_CMD = {
    "sub": "\\textsubscript",
    "sup": "\\textsuperscript",
    "i": "\\emph",
    "em": "\\emph",
    "scp": "\\textsc",
    "b": "\\textbf",
    "strong": "\\textbf",
}


_BIB_PROTECT = re.compile(r"[A-Za-z0-9]+")


def _needs_case_protection(word: str) -> bool:
    """True for acronym/formula tokens a bibliography style must not
    lowercase: an internal capital (``DFT``, ``NaCl``, ``pH``) or a digit
    alongside a capital (``CO2``, ``TiO2``). Plain words (``Study``,
    ``2020``) and a lone leading capital are left to the style."""
    has_digit = any(c.isdigit() for c in word)
    has_upper = any(c.isupper() for c in word)
    return any(c.isupper() for c in word[1:]) or (has_digit and has_upper)


def _bib_text(text: str, *, protect: bool = False) -> str:
    """A bibliography title / journal string → LaTeX. Crossref-style
    inline HTML (``<sub>``, ``<sup>``, ``<i>``/``<em>``, ``<scp>``,
    ``<b>``) becomes the matching text command, any other tag is
    stripped, HTML entities are decoded, ``$…$`` math passes through
    verbatim, and BibTeX case-protection braces outside math are
    dropped (escaped they would print literally). ``protect=True`` (titles)
    then re-brace acronym/formula tokens outside math and tags
    (``{DFT}``, ``{CO2}``) so biblatex/BibTeX sentence-casing keeps them."""
    stash: list[str] = []

    def _keep(rendered: str) -> str:
        stash.append(rendered)
        return f"\x00{len(stash) - 1}\x00"

    s = _MATH.sub(
        lambda m: (
            _keep(_math_comment_safe(m.group(0)))
            if _math_braces_balanced(m.group(0)) and _math_plausible(m.group(0))
            else m.group(0)
        ),
        text,
    )

    def _tag(m: re.Match[str]) -> str:
        cmd = _BIB_TAG_CMD.get(m.group(2).lower())
        if cmd is None:
            return ""
        return _keep("}" if m.group(1) else cmd + "{")

    s = _BIB_TAG.sub(_tag, s)
    s = html.unescape(s).replace("{", "").replace("}", "")
    if protect:
        s = _BIB_PROTECT.sub(
            lambda m: (
                _keep("{" + m.group(0) + "}")
                if _needs_case_protection(m.group(0))
                else m.group(0)
            ),
            s,
        )
    s = _tex(s)
    for _ in range(len(stash) + 1):
        s, n = re.subn(r"\x00(\d+)\x00", lambda m: stash[int(m.group(1))], s)
        if not n:
            break
    return s


def _affil_tex(org: str, ror: str) -> str:
    """One affiliation's rendered LaTeX — the org name, hyperlinked to its
    ROR id when known (hyperref is loaded in the preamble; ``\\url``-safe
    id, org text escaped)."""
    body = _tex(org) if org else _tex(ror)
    if ror:
        # ROR ids are simple https URLs; keep the target raw (no escape).
        return f"\\href{{{ror}}}{{{body}}}"
    return body


def build_author_block(authors_raw: Any, *, fallback: str) -> str:
    """The ``\\author{}`` (+ ``authblk`` ``\\affil{}``) block for the title.

    From a draft ref's ``authors`` column: one ``\\author[marks]{Name}``
    per author + one ``\\affil[i]{Org}`` per distinct affiliation (ROR
    hyperlinked), deduped + numbered by :func:`build_byline`. A single
    shared affiliation drops the numbers. An author with an ``orcid``
    gets the ``\\orcidlink{<iD>}`` icon after the name (the preamble
    defines the macro as an https://orcid.org hyperlink). When the draft
    has no authors the block degrades to a single ``\\author{<fallback>}``
    (the legacy ``meta.author`` string), so old drafts export unchanged.
    """
    byline = build_byline(authors_raw)
    people = byline["authors"]
    if not people:
        return f"\\author{{{_tex(fallback)}}}"
    lines: list[str] = []
    multi = byline["multi"]
    for a in people:
        opt = f"[{a['sup']}]" if (multi and a["sup"]) else ""
        orcid = f"\\,\\orcidlink{{{a['orcid']}}}" if a.get("orcid") else ""
        lines.append(f"\\author{opt}{{{_tex(a['name'])}{orcid}}}")
    for aff in byline["affiliations"]:
        opt = f"[{aff['index']}]" if multi else ""
        lines.append(f"\\affil{opt}{{{_affil_tex(aff['org'], aff['ror'])}}}")
    return "\n".join(lines)


def build_source_appendix(
    bundle: Any,
    warnings: list[str],
    *,
    retraction_override: list[Any] | None = None,
) -> str:
    """A ``pdfpages`` appendix that inlines every cited source PDF the
    host holds, one bookmarked entry each. Empty string when nothing is
    present and no override was taken.

    Each present source gets an ``\\addcontentsline`` (TOC/PDF-bookmark
    entry) then ``\\includepdf[pages=-]`` for all its pages. Missing
    sources become a ``% not bundled`` comment + a warning, recording
    the gap without breaking the build.

    ``retraction_override`` is the legacy audit list of retracted cited
    papers requested by ``ignore_retractions=1``. A non-empty list adds
    a "Retracted citations" subsection even when no source PDFs are bundled.
    """
    present = bundle.present
    override = list(retraction_override or [])
    if not present and not override:
        # No PDFs to inline and no override to record — a bare
        # "\appendix \section" with only comments would still typeset an
        # empty section; skip the appendix entirely.
        return ""
    lines = ["\\clearpage", "\\appendix", "\\section{Referenced Sources}"]
    from precis.export.sources import safe_source_filename

    for e in present:
        heading = _tex(e.title)
        fname = safe_source_filename(e.slug)
        lines += [
            "\\phantomsection",
            f"\\addcontentsline{{toc}}{{subsection}}{{{heading}}}",
            f"\\includepdf[pages=-]{{sources/{fname}.pdf}}",
        ]
    for e in bundle.missing:
        warnings.append(f"source {e.slug!r} not bundled: {e.reason or 'unknown'}")
        lines.append(f"% not bundled: {e.kind or 'source'}:{e.slug} — {e.reason}")
    if override:
        lines += [
            "\\subsection*{Retracted citations}",
            "The following cited paper(s) are retracted:",
            "\\begin{itemize}",
        ]
        for p in override:
            status = _tex(
                getattr(p, "label", "") or getattr(p, "status", "") or "retracted"
            )
            lines.append(f"\\item {_tex(p.title)} ({_tex(p.slug)}) --- {status}")
        lines.append("\\end{itemize}")
    return "\n".join(lines)


def build_unverified_claims_section(trust: Any) -> str:
    """An unnumbered "Unverified claims" end-matter section — one entry
    per finding that rendered with a trust mark (trust-surfaces export
    marking), listing the claim title, its state, and what it's waiting on.
    Empty string when nothing was marked (``trust`` is ``None`` or has no
    accumulated marks), so a clean draft's output is unaffected. Entry
    wording is shared with the docx exporter via
    :func:`precis.export._trust_marks.unverified_claims_entries`."""
    entries = unverified_claims_entries(trust)
    if not entries:
        return ""
    lines = ["\\section*{Unverified claims}", ""]
    for title, tag, detail in entries:
        lines.append(f"\\par\\noindent {_tex(title)} ({tag}){_tex(detail)}")
    return "\n".join(lines)


def build_published_claims_section(
    store: Any, trust: Any, claim_cites: dict[int, list[str]] | None = None
) -> str:
    """An unnumbered "Published claim artifacts" end-matter section — one
    entry per cited claim hub whose nanopub publish row is minted
    (signed/anchored/published): the frozen AIDA sentence, the trusty
    URI, and the shared status wording. Empty string when nothing cited
    is minted, so nanopub-free drafts export byte-identically. Entries
    come from :func:`precis.export._nanopub_appendix.published_claim_entries`,
    shared with the docx exporter.

    One ``itemize`` bullet per claim: sentence, ``Sources`` (a ``\\cite`` of
    the keys the claim's cite sites already put in the body — ``claim_cites``
    from the render pass; never a key the body didn't cite, so
    ``refs.bib`` is unchanged by this section), the artifact URL and status.
    Unlike the docx table there is no "cited in" part: the LaTeX render
    pass tracks no section numbers (``\\cref`` numbers them at compile
    time)."""
    entries = published_claim_entries(store, trust)
    if not entries:
        return ""
    claim_cites = claim_cites or {}
    lines = [
        "\\appendix",
        f"\\section{{{_NANOPUB_SECTION_TITLE}}}",
        "",
        "\\begin{itemize}",
    ]
    for e in entries:
        parts = [f"``{_tex(e.sentence)}''"]
        keys = claim_cites.get(e.fid, [])
        if keys:
            parts.append(f"Sources: \\cite{{{','.join(keys)}}}")
        parts.append(f"\\url{{{e.trusty_uri}}} --- {_tex(e.status_text)}")
        lines.append("\\item " + "; ".join(parts))
    lines.append("\\end{itemize}")
    return "\n".join(lines)


def _verbatim_safe(line: str) -> str:
    """Neutralize a literal ``\\end{verbatim}`` inside a verbatim block —
    quest/pathway titles are free agent-authored text, and the verbatim
    scanner would treat the substring as the environment close, turning
    everything after it into live LaTeX (structural injection / compile
    break). Mangling the token (``(!)``) keeps the rest of the line intact."""
    return line.replace("\\end{verbatim}", "\\end{verbatim(!)}")


def build_data_package_section(entries: list[DataPackageFigure]) -> str:
    """A "Data package" end-matter section — one small-print (7 pt
    monospace) header + table per figure that carried a
    ``data_package`` snapshot (draft-pathway-figures-data-package.md),
    plus the ``\\embedfile`` attachment of the JSON sidecar. Empty string
    when no figure carried a snapshot, so a snapshot-free draft's output is
    byte-identical to before. Header + table lines come from
    :func:`precis.export._data_package.header_lines` /
    :func:`~precis.export._data_package.table_lines`, shared with the docx
    exporter so the two never print different numbers."""
    if not entries:
        return ""
    lines = [
        "\\clearpage",
        f"\\section*{{{_DATA_PACKAGE_SECTION_TITLE}}}",
        "",
        (
            "A machine-readable copy of this data is embedded in this PDF as "
            f"\\texttt{{{_DATA_PACKAGE_SIDECAR_NAME}}} (extract with "
            "\\texttt{pdfdetach}) and shipped alongside this export."
        ),
        "",
        (
            f"\\embedfile[mimetype=application/json,"
            f"desc={{Data package (JSON)}}]{{{_DATA_PACKAGE_SIDECAR_NAME}}}"
        ),
        "",
    ]
    for fig in entries:
        lines.append(f"\\subsection*{{{_tex(fig.caption)}}}")
        lines.append("{\\fontsize{7}{8.4}\\selectfont")
        lines.append("\\begin{verbatim}")
        lines.extend(_verbatim_safe(ln) for ln in header_lines(fig))
        lines.append("")
        lines.extend(_verbatim_safe(ln) for ln in table_lines(fig))
        lines.append("\\end{verbatim}")
        lines.append("}")
        lines.append("")
    return "\n".join(lines).rstrip()


def build_ai_contributions_section(
    store: Any, ref_id: int, *, cite_context: _Ctx | None = None
) -> str:
    """The generated "AI contributions" end-matter section (gr725421):
    one line per recorded contribution — the writing models on the
    draft's chunks and logged runs and on the claim hubs it cites,
    precis itself (cited whole through the normal citation path), the
    background summariser and embedder models — ending in a red marked
    line asking the human authors to state what they checked. Always
    non-empty (the fallback lines say "not recorded" rather than
    vanishing). Called only when the draft has no author-written
    section under that heading. Entries come from
    :func:`precis.export._ai_contributions.ai_contribution_entries`,
    shared with the docx exporter."""
    from precis.export._ai_contributions import ai_contribution_entries

    ctx = cite_context or _Ctx(keymap={}, known_handles=set(), store=store)
    lines = ["\\section*{AI contributions}", ""]
    for entry in ai_contribution_entries(store, ref_id):
        text = _tex(entry.text)
        if entry.cite:
            mark = _cite(entry.cite, ctx)
            if not ctx.footnote_refs:
                text += " " if ctx.patent_mode else "~"
            text += _merge_adjacent_cites(mark, ctx).removesuffix("\x02")
        if entry.marked:
            text = "\\textcolor{red}{" + text + "}"
        lines.append(f"\\par\\noindent {text}")
    return "\n".join(lines)


def build_supplement_section(entries: list[Any]) -> str:
    """Format the shared supplement entries without assigning numbers here."""
    rows = [
        r"\section*{Data Supplement}",
        *_LT_COUNTER_GUARD_OPEN,
        r"\begin{longtable}{p{0.10\linewidth}p{0.16\linewidth}p{0.64\linewidth}}",
        r"Entry & Kind & Description \\ \hline",
    ]
    rows.extend(
        f"{_tex(e.number)} & {_tex(e.kind)} & {_tex(e.description)} \\\\"
        for e in entries
    )
    rows.append(r"\end{longtable}")
    rows += _LT_COUNTER_GUARD_CLOSE
    return "\n".join(rows) + "\n"


def assemble_document(
    *,
    title: str,
    author_block: str,
    body: str,
    acronyms: str,
    appendix: str = "",
    doc_type: str = "",
    remarkable: bool = False,
    unverified_section: str = "",
    published_section: str = "",
    data_package_section: str = "",
    ai_contributions_section: str = "",
    extra_preamble: str = "",
    bib_style: str = _BIB_STYLE_DEFAULT,
    title_tex: str | None = None,
) -> str:
    """Assemble the full ``main.tex`` around the checked-in preamble.

    ``bib_style`` is a canonical biblatex style from :data:`_BIB_STYLES`
    (resolve a caller's request with :func:`resolve_bib_style`); it replaces
    the preamble's ``style=numeric-comp``.

    ``author_block`` is the pre-rendered ``\\author{}``/``\\affil{}``
    lines from :func:`build_author_block` (already escaped).
    ``appendix`` is an optional pre-rendered block (e.g. the
    ``pdfpages`` referenced-sources appendix) placed after the
    bibliography.

    ``doc_type='patent'`` suppresses the bibliography
    (``\\addbibresource``/``\\printbibliography``) — a patent
    specification cites prior art in the running text, not a reference
    list. ``remarkable=True`` injects the reMarkable-2 page geometry
    after the preamble.

    ``unverified_section``/``published_section``/``data_package_section``
    (:func:`build_unverified_claims_section`/
    :func:`build_published_claims_section`/
    :func:`build_data_package_section`) are optional pre-rendered blocks
    placed in :data:`~precis.export._back_matter.BACK_MATTER_ORDER`
    (unverified, data package, bibliography, glossaries, AI contributions,
    published, sources appendix) — each empty-means-absent (AC 6: an
    all-clean draft's output is unchanged).

    ``extra_preamble`` injects right after the checked-in preamble (same
    slot as the reMarkable geometry) — :func:`export_draft` passes
    ``\\usepackage{embedfile}`` here when the data-package section is
    non-empty, so a snapshot-free export never loads the package.
    """
    patent_mode = doc_type == _PATENT_DOC_TYPE
    parts = [
        _preamble_text(bib_style).rstrip(),
        "",
    ]
    if extra_preamble:
        parts += [extra_preamble, ""]
    if remarkable:
        parts += [_REMARKABLE_GEOMETRY, ""]
    if not patent_mode:
        parts.append("\\addbibresource{refs.bib}")
    parts.append("\\makeglossaries")
    if acronyms:
        parts += ["", "% ── acronyms (auto-generated from defined terms) ──", acronyms]
    parts += [
        "",
        f"\\title{{{title_tex if title_tex is not None else _tex(title)}}}",
        author_block,
        "\\date{\\today}",
        "",
        "\\begin{document}",
        "\\maketitle",
        "",
        body.rstrip(),
        "",
    ]
    # Back matter in the one order both exporters share
    # (``export/_back_matter.py``); absent blocks are ``None``, and the
    # walker decides which apply (no references in patent mode).
    back: dict[str, str | None] = {
        "unverified": unverified_section or None,
        "data_package": data_package_section or None,
        "references": "\\printbibliography",
        "acronyms": "\\printglossaries",
        "ai_contributions": ai_contributions_section or None,
        "published": published_section or None,
        "sources": appendix or None,
    }
    for name, block in walker.back_matter(back, patent=patent_mode):
        LatexRenderer.back_matter(parts, name, block)
    parts += ["\\end{document}", ""]
    return "\n".join(parts)


# ── poster genre ──────────────────────────────────────────────

_POSTER_COLUMNS = 3
_POSTER_COLUMN_SLOTS = ("One", "Two", "Three")


#: Poster section grouping is the walker's (:func:`walker.poster_sections`).
_poster_sections = walker.poster_sections


def _poster_column_index(hint: int | None, counts: list[int]) -> int:
    """Column for a section: an in-range ``poster_column`` hint wins;
    otherwise the currently least-populated column (reading order is
    preserved within a column)."""
    if hint is not None and 1 <= hint <= _POSTER_COLUMNS:
        return hint - 1
    return min(range(_POSTER_COLUMNS), key=lambda i: counts[i])


def _export_poster(
    store: Store,
    ref: Any,
    *,
    target_dir: Path,
    doi_links: bool,
    library_links: bool,
    withheld_figures: frozenset[str],
    record_override: bool = False,
    record_lint: bool = True,
    audience: str = "dev",
    repeat_cites: bool = False,
) -> ExportResult:
    """Render a ``doc_type='poster'`` draft into a compilable A0 project:
    the packaged ``poster.tex`` with the resolved branding profile
    injected (role ``\\definecolor``s, font package line, logo strip), the
    draft's sections as ``block``s in the three stretch columns, logo
    images under ``logos/``, figures under ``pics/``, and the resolved
    profile as ``poster_profile.json``.

    Section→column packing reads each top-level heading's
    ``meta.poster_column`` (laid down by the ``poster`` scaffold);
    unhinted sections fill the currently emptiest column. A
    references-titled block gets ``\\printbibliography``; without one a
    References block is appended to column 3 when cites exist. Raises
    :class:`~precis.export.poster_profile.PosterValidationError` on a
    failed profile check — the export fails before anything compiles.
    """
    from precis import profiles
    from precis.export.audience import for_export, guard_artifacts
    from precis.export.poster_profile import ALLOWED_FONTS, resolve_and_validate
    from precis.export.supplement import write_supplement

    profile = resolve_and_validate(
        getattr(ref, "meta", None),
        user_default=profiles.draft_user_default(store, ref),
        logo_resolver=lambda fid: walker.figure_logo_asset(store, fid),
    )

    chunks = store.drafts.reading_order(ref.id)
    title_dc = _title_heading_dc(chunks, getattr(ref, "title", None))
    back_matter = _back_matter_handles(chunks, title_dc)
    shift = walker.depth_shift(chunks, title_dc)

    def depth_of(c: Any) -> int:
        return max(0, int(c.depth) - shift)

    abbrevs: dict[str, str] = store.drafts.defined_abbrevs(ref.id)
    from precis.config import load_config

    cfg = load_config()
    ctx = _Ctx(
        keymap=_acronym_keymap(abbrevs),
        abbrevs=abbrevs,
        known_handles={c.dc for c in chunks},
        store=store,
        audience=for_export(store, audience, chunks=chunks),
        legacy_to_dc=walker.legacy_map(chunks),
        doc_type=_POSTER_DOC_TYPE,
        doi_links=doi_links,
        library_links=library_links,
        library_label=cfg.library_label,
        library_search_url=cfg.library_search_url,
        withheld_figures=withheld_figures,
        repeat_cites=repeat_cites,
        poster=True,
    )
    ctx.warnings.extend(ctx.audience.warnings)
    for chunk in chunks:
        lint_export_glyphs(
            preprocess_draft_inline(chunk.text or ""),
            chunk.dc,
            ctx.warned_glyphs,
            ctx.warnings,
        )

    document_title = _render_document_title(ref, ctx, thanks=False)
    sections = _poster_sections(chunks, depth_of, title_dc)
    bodies: list[tuple[str, int | None, list[str]]] = []
    title_markup: list[tuple[str, str, str]] = []
    for title, hint, members in sections:
        title_tex = _render_moving_arg(title, ctx, heading=True)
        title_markup.append(
            (title_tex, "\n".join(_flush_supplement_notes(ctx)), _heading_glsadd(ctx))
        )
        lines = _render_chunk_lines(
            members,
            ctx,
            depth_of=depth_of,
            title_dc=title_dc,
            back_matter=back_matter,
        )
        bodies.append((title, hint, lines))
    # gr725421: the generated "AI contributions" block — the ruling is
    # every export, poster included. Its software-record cite registers
    # before the ``ctx.cited`` checks below, so a poster whose only cite
    # is this one still gets biblatex and a References block.
    ai_block: list[str] = []
    if not walker.has_ai_contributions(chunks, getattr(ref, "title", None)):
        from precis.export._ai_contributions import ai_contribution_entries

        for entry in ai_contribution_entries(store, ref.id):
            text = _tex(entry.text)
            if entry.cite:
                text += f"~\\cite{{{entry.cite}}}"
                walker.register(ctx.cited, entry.cite)
            if entry.marked:
                text = "\\textcolor{red}{" + text + "}"
            ai_block.append(f"\\par\\noindent {text}")
    if ctx.cited:
        # \printbibliography lands inside a references-titled block when
        # the draft scaffolded one, else as an extra block on column 3.
        if not any((t or "").strip().casefold() == "references" for t, _, _ in bodies):
            bodies.append(("References", _POSTER_COLUMNS, ["\\printbibliography"]))
        else:
            for _t, _h, lines in bodies:
                if (_t or "").strip().casefold() == "references":
                    lines.append("\\printbibliography")
    if ai_block:
        bodies.append(("AI contributions", None, ai_block))
    columns: list[list[str]] = [[] for _ in range(_POSTER_COLUMNS)]
    counts = [0] * _POSTER_COLUMNS
    for i, (title, hint, lines) in enumerate(bodies):
        col = _poster_column_index(hint, counts)
        counts[col] += 1
        block_lines = "\n".join(lines).strip()
        if i < len(title_markup):
            title_tex, title_notes, title_terms = title_markup[i]
        else:
            title_tex = _render_moving_arg(title, ctx, heading=True)
            title_notes = "\n".join(_flush_supplement_notes(ctx))
            title_terms = _heading_glsadd(ctx)
        block = (
            f"\\begin{{block}}{{{title_tex}}}{title_terms}\n"
            f"{title_notes}{block_lines}\n\\end{{block}}"
        )
        columns[col].append(block)

    if audience == "external":
        entries = ctx.audience.entries
        rows = [r"\begin{tabular}{llp{0.65\linewidth}}"]
        rows.extend(
            f"{_tex(e.number)} & {_tex(e.kind)} & {_tex(e.description)} \\\\"
            for e in entries
        )
        rows.append(r"\end{tabular}")
        columns[-1].append(
            "\\begin{block}{Data supplement}\n" + "\n".join(rows) + "\n\\end{block}"
        )
        write_supplement(entries, target_dir / "supplement.zip")

    # Logo strip + profile sidecar.
    logo_runs: list[str] = []
    logo_files: list[tuple[str, bytes]] = []
    for i, logo in enumerate(profile.ordered_logos(), start=1):
        asset = walker.figure_logo_asset(store, logo.figure)
        assert asset is not None  # validation already resolved each logo
        data, ext = asset
        rel = f"logos/logo{i:02d}.{ext}"
        logo_files.append((rel, data))
        logo_runs.append(
            f"\\includegraphics[height={logo.height_cm}cm]{{{rel}}}"
            f"% {logo.alt or logo.figure}"
        )
    strip_on = bool(logo_runs or profile.sponsor_line.strip())

    title = (ref.title or ref.slug or "Untitled").split("\n", 1)[0]
    byline = build_byline(getattr(ref, "authors", None))
    authors = ", ".join(a["name"] for a in byline["authors"]) or str(
        (ref.meta or {}).get("author") or ""
    )
    affiliations = "; ".join(a["org"] for a in byline["affiliations"])

    inject = [f"% ── poster profile: {profile.name} ──"]
    for role in sorted(profile.palette):
        inject.append(
            f"\\definecolor{{{role}}}{{HTML}}{{{profile.palette[role].lstrip('#').upper()}}}"
        )
    font_line = ALLOWED_FONTS.get(profile.fonts.get("body", "lmodern"), "")
    if font_line:
        inject.append(font_line)
    if ctx.cited:
        inject.append("\\usepackage[backend=biber]{biblatex}")
        inject.append("\\addbibresource{refs.bib}")
        if doi_links or library_links:
            inject.append(_CITE_LINK_PREAMBLE)
    inject.append(
        f"\\renewcommand{{\\PosterTitle}}{{{document_title if document_title is not None else _tex(title)}}}"
    )
    inject.append(f"\\renewcommand{{\\PosterAuthors}}{{{_tex(authors)}}}")
    inject.append(f"\\renewcommand{{\\PosterAffiliations}}{{{_tex(affiliations)}}}")
    for name, col_blocks in zip(_POSTER_COLUMN_SLOTS, columns):
        inject.append(
            f"\\renewcommand{{\\PosterColumn{name}}}{{{chr(10).join(col_blocks)}}}"
        )
    if strip_on:
        strip = "\\hspace{1.5em}%\n".join(logo_runs)
        if profile.sponsor_line.strip():
            strip += f"\\hfill{{\\large {_tex(profile.sponsor_line)}}}"
        inject.append(f"\\renewcommand{{\\PosterStrip}}{{\\PosterStripBox{{{strip}}}}}")

    head, sep, tail = _template_text("poster.tex").rpartition("\\begin{document}")
    assert sep, "poster.tex lost its \\begin{document} anchor"
    main_tex = head + "\n".join(inject) + "\n" + sep + tail
    bib_text = (
        build_bib(
            store,
            ctx.cited,
            ctx.warnings,
            doi_links=doi_links,
            library_links=library_links,
            library_label=ctx.library_label,
            library_search_url=ctx.library_search_url,
        )
        if ctx.cited
        else ""
    )

    if record_override:
        record_override_event(store, ref, ctx.trust)

    profile_path = target_dir / "poster_profile.json"
    profile_path.write_text(
        json.dumps(profile.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    for relpath, data in [*ctx.figures, *logo_files]:
        dest = target_dir / relpath
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)

    main_path = target_dir / "main.tex"
    bib_path = target_dir / "refs.bib"
    latexmkrc_path = target_dir / ".latexmkrc"
    main_path.write_text(main_tex, encoding="utf-8")
    bib_path.write_text(bib_text, encoding="utf-8")
    latexmkrc_path.write_text(_template_text("latexmkrc"), encoding="utf-8")

    if audience == "external":
        guard_artifacts(
            store,
            ref,
            [main_path, bib_path, target_dir / "supplement.zip"],
            cited=ctx.cited,
            entries=ctx.audience.entries,
        )

    if record_lint:
        note_export_lint(store, ref, ctx.warnings)

    return ExportResult(
        main_tex=main_path,
        bib=bib_path,
        preamble=profile_path,
        latexmkrc=latexmkrc_path,
        cited_slugs=ctx.cited,
        acronyms=abbrevs,
        warnings=ctx.warnings,
        poster_profile=profile_path,
    )


def export_draft(
    store: Store,
    ref: Any,
    *,
    target_dir: Path,
    include_sources: bool = False,
    doc_type: str | None = None,
    remarkable: bool = False,
    retraction_override: list[Any] | None = None,
    retraction_check: str = "none",
    retraction_report: Any = None,
    doi_links: bool = True,
    library_links: bool = True,
    bib_style: str | None = None,
    withheld_figures: frozenset[str] = frozenset(),
    claim_appendix: bool = True,
    record_override: bool = False,
    record_lint: bool = True,
    audience: str = "dev",
    repeat_cites: bool = False,
) -> ExportResult:
    """Render a draft into a compilable LaTeX project under
    ``target_dir``: ``main.tex`` + ``refs.bib`` + a copy of the
    checked-in ``preamble.tex`` (so the project is self-contained).

    ``include_sources=True`` additionally copies every cited source PDF the
    host holds into ``target_dir/sources/`` and appends them as a
    ``pdfpages`` appendix, so the compiled PDF is self-contained (report +
    its referenced papers / datasheets). Sources the host can't locate are
    listed in ``ExportResult.warnings`` and ``source_bundle.missing``.

    ``retraction_override`` (only meaningful with ``include_sources=True``)
    is forwarded to :func:`build_source_appendix` — see there for what it
    records.

    ``doi_links=False`` / ``library_links=False`` independently turn off the
    external links on each ``[n]`` and the library link in the bibliography
    entry (:func:`build_bib`) — default both on. ``claim_appendix=False`` omits the "Published claim artifacts"
    appendix. ``repeat_cites=True`` prints
    every cite mark (default: a mark equal to the previous one in its
    paragraph is dropped).

    ``bib_style`` picks the biblatex bibliography style (see
    :data:`_BIB_STYLES`): the explicit argument wins, else the draft's own
    ``meta.workspace.style``, else ``numeric-comp``. An unsupported value
    keeps the default and adds a warning to ``ExportResult.warnings``.

    ``withheld_figures`` are ``dc`` handles of uncleared third-party figures
    waived under ``placeholder_figures``: each renders as a framed "withheld
    pending permission" box (caption kept), never its image.

    ``record_override=True`` writes the ``ref_events`` ``export_override``
    audit row when the export folded finding(s) via an author's override
    (gr491602 — the export itself is a read; only the explicit write ops —
    the ``draft_export``/``remarkable_send`` jobs and the CLI — pass it).

    Glyph and math lint warnings are summarized on the draft. Use
    ``record_lint=False`` for dry runs and read-only downloads.

    ``audience='dev'`` links record handles to the configured application.
    ``external`` instead numbers them in a Data Supplement, adds descriptive
    footnotes and writes ``supplement.zip`` beside the project. Private URLs
    in prose refuse the export; missing stored evidence is recorded as absent."""
    from precis.export import guard_exportable, guard_no_secrets
    from precis.export._ref_cache import RefLookupMemo
    from precis.export.audience import guard_artifacts, guard_audience
    from precis.export.supplement import write_supplement

    # Same per-export memo the docx path applies (gr493192): render, bib
    # and the sources appendix re-read a handful of refs at every marker,
    # so one memo over the whole build collapses the round trips.
    mstore: Any = RefLookupMemo(store)

    progress.report("reading the draft")
    guard_exportable(ref)
    guard_no_secrets(store, ref)
    guard_audience(store, ref, audience)
    if audience == "external":
        library_links = False
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    # doc_type drives the citation genre. Caller may pass it (the export
    # worker already loads the project Workspace); otherwise fall back to
    # the draft ref's own cascaded ``meta.workspace.doc_type``.
    if doc_type is None:
        ws = Workspace.from_meta(getattr(ref, "meta", None))
        doc_type = ws.doc_type if ws else ""
    if doc_type == _POSTER_DOC_TYPE:
        return _export_poster(
            mstore,
            ref,
            target_dir=target_dir,
            doi_links=doi_links,
            library_links=library_links,
            withheld_figures=withheld_figures,
            record_override=record_override,
            record_lint=record_lint,
            audience=audience,
            repeat_cites=repeat_cites,
        )
    patent_mode = doc_type == _PATENT_DOC_TYPE
    if not (bib_style or "").strip():
        ws_style = Workspace.from_meta(getattr(ref, "meta", None))
        bib_style = ws_style.style if ws_style else ""
    resolved_style, style_warning = resolve_bib_style(bib_style)
    # reMarkable footnote mode is orthogonal to genre but meaningless without a
    # bibliography, so it yields to patent-spec mode (in-text cites, no bib).
    remarkable = remarkable and not patent_mode

    rendered = render_body(
        mstore,
        ref,
        doc_type=doc_type,
        footnote_refs=remarkable,
        doi_links=doi_links,
        library_links=library_links,
        withheld_figures=withheld_figures,
        audience=audience,
        repeat_cites=repeat_cites,
    )
    if style_warning and not patent_mode:
        rendered.warnings.append(style_warning)
    cite_links = (doi_links or library_links) and not patent_mode
    acronyms_tex = build_acronyms(rendered.acronyms, rendered.acronym_keys)
    # Capture the author's citations before the generated section registers
    # the software record for the bibliography.
    body_cite_count = len(rendered.cited_slugs)
    ai_contributions_tex = ""
    if not rendered.has_ai_contributions:
        ai_contributions_tex = build_ai_contributions_section(
            mstore,
            ref.id,
            cite_context=_Ctx(
                keymap={},
                known_handles=set(),
                store=mstore,
                cited=rendered.cited_slugs,
                warnings=rendered.warnings,
                doc_type=doc_type or "",
                footnote_refs=remarkable,
                doi_links=doi_links,
                library_links=library_links and audience != "external",
            ),
        )
    # A patent specification has no bibliography — everything is cited
    # in-text, so ``cited_slugs`` stays empty and refs.bib is a stub.
    from precis.config import load_config

    cfg = load_config()
    bib_text = (
        ""
        if patent_mode
        else build_bib(
            mstore,
            rendered.cited_slugs,
            rendered.warnings,
            doi_links=doi_links,
            library_links=library_links,
            library_label=cfg.library_label,
            library_search_url=cfg.library_search_url,
            bib_style=resolved_style,
        )
    )
    title = (ref.title or ref.slug or "Untitled").split("\n", 1)[0]
    fallback = str((ref.meta or {}).get("author") or "precis")
    author_block = build_author_block(getattr(ref, "authors", None), fallback=fallback)

    appendix_tex = ""
    source_bundle = None
    if include_sources:
        from precis.export.sources import collect_cited_sources, safe_source_filename

        source_bundle = collect_cited_sources(
            mstore,
            ref,
            cited_slugs=rendered.cited_slugs[:body_cite_count],
        )
        if source_bundle.present:
            src_dir = target_dir / "sources"
            src_dir.mkdir(parents=True, exist_ok=True)
            for e in source_bundle.present:
                assert e.local_path is not None
                shutil.copyfile(
                    e.local_path, src_dir / f"{safe_source_filename(e.slug)}.pdf"
                )
        appendix_tex = build_source_appendix(
            source_bundle, rendered.warnings, retraction_override=retraction_override
        )

    from precis.export.retraction import (
        draft_retraction_report,
        retraction_coverage_entries,
    )

    coverage = retraction_coverage_entries(
        retraction_report
        if retraction_report is not None
        else draft_retraction_report(mstore, ref, cited_slugs=rendered.cited_slugs),
        retraction_check,
    )
    unverified_tex = build_unverified_claims_section(rendered.trust)
    if coverage:
        unverified_tex += "\n\\section*{Retraction coverage}\n"
        for text, red in coverage:
            line = _tex(text)
            unverified_tex += ("\\textcolor{red}{" + line + "}" if red else line) + "\n"
    published_tex = (
        build_published_claims_section(mstore, rendered.trust, rendered.claim_cites)
        if claim_appendix
        else ""
    )
    data_package_tex = build_data_package_section(rendered.data_package)
    if audience == "external":
        data_package_tex += build_supplement_section(rendered.supplement)
        write_supplement(rendered.supplement, target_dir / "supplement.zip")
    main_tex = assemble_document(
        title=title,
        title_tex=rendered.title_tex,
        author_block=author_block,
        body=rendered.body,
        acronyms=acronyms_tex,
        appendix=appendix_tex,
        doc_type=doc_type,
        remarkable=remarkable,
        unverified_section=unverified_tex,
        published_section=published_tex,
        data_package_section=data_package_tex,
        ai_contributions_section=ai_contributions_tex,
        extra_preamble="\n".join(
            ([_CITE_LINK_PREAMBLE] if cite_links else [])
            + (["\\usepackage{embedfile}"] if data_package_tex else [])
        ),
        bib_style=resolved_style,
    )
    # ``ref_events`` export record (the trust-surfaces override audit) — one row
    # naming every finding this export rendered clean only via an author's
    # override. Written only on an explicit record request (gr491602: the
    # export itself is a read); no-op when nothing was overridden.
    if record_override:
        record_override_event(mstore, ref, rendered.trust)

    # Materialise figure images beside main.tex — the body
    # references them as pics/<dc>.<ext> via \includegraphics.
    if rendered.figures:
        pics_dir = target_dir / "pics"
        pics_dir.mkdir(parents=True, exist_ok=True)
        for relpath, data in rendered.figures:
            (target_dir / relpath).write_bytes(data)

    # The JSON sidecar (data-package durability tier 3) — canonical copy
    # source, since a publisher's re-typesetting strips the embedded PDF
    # attachment. Only written when ≥1 figure carried a snapshot.
    data_package_path: Path | None = None
    if rendered.data_package:
        data_package_path = target_dir / _DATA_PACKAGE_SIDECAR_NAME
        data_package_path.write_text(
            sidecar_json(rendered.data_package), encoding="utf-8"
        )

    main_path = target_dir / "main.tex"
    bib_path = target_dir / "refs.bib"
    preamble_path = target_dir / "preamble.tex"
    latexmkrc_path = target_dir / ".latexmkrc"
    main_path.write_text(main_tex, encoding="utf-8")
    bib_path.write_text(bib_text, encoding="utf-8")
    preamble_path.write_text(_preamble_text(resolved_style), encoding="utf-8")
    # The .latexmkrc makes a bare `latexmk -pdf main.tex` run biber +
    # makeglossaries, so the project is self-contained / reproducible.
    latexmkrc_path.write_text(_template_text("latexmkrc"), encoding="utf-8")

    if audience == "external":
        guard_artifacts(
            mstore,
            ref,
            [main_path, bib_path, preamble_path, target_dir / "supplement.zip"],
            cited=rendered.cited_slugs,
            entries=rendered.supplement,
        )

    if record_lint:
        note_export_lint(store, ref, rendered.warnings)

    return ExportResult(
        main_tex=main_path,
        bib=bib_path,
        preamble=preamble_path,
        latexmkrc=latexmkrc_path,
        cited_slugs=rendered.cited_slugs,
        acronyms=rendered.acronyms,
        warnings=rendered.warnings,
        source_bundle=source_bundle,
        data_package_path=data_package_path,
    )


__all__ = [
    "ExportResult",
    "RenderResult",
    "assemble_document",
    "build_acronyms",
    "build_ai_contributions_section",
    "build_author_block",
    "build_bib",
    "build_data_package_section",
    "build_published_claims_section",
    "build_source_appendix",
    "build_unverified_claims_section",
    "export_draft",
    "render_body",
    "resolve_bib_style",
]
