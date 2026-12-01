"""Advisory notation lint for taproot claim sentences.

A claim hub's sentence is hashed into its ``pub_id`` via
:func:`precis.identity.normalize_text_for_hash` (NFKD-fold, lowercase,
whitespace-collapse). NFKD forgives some spelling differences for free
(``cm²``≡``cm2``, ``C₆₀``≡``C60``) but does **not** forgive the rest — a
TeX fragment, an ASCII caret, digit grouping, an ASCII ``x`` for
multiplication, and so on each hash to a *different* ``pub_id`` than the
UTF-8-canonical spelling of the identical claim. Two agents writing the
same claim with different notation therefore mint two hubs instead of
converging on one — see `precis-notation-canon.md`, which is the spec
this module enforces (including its three carve-outs: quote-containment,
never-convert-the-paper's-unit, and nomenclature hyphens like ``5-8-5``
aren't minus signs).

:func:`lint_notation` is advisory only: it never raises, never rewrites
the sentence, and never blocks a write. It exists to surface the drift at
mint/reword time (`taproot/authoring.py::seed_claim_hub`,
`taproot/hub.py::refine_claim_sentence`) so a caller can fix notation
before it silently forks a hub.

**Canon v2** (me691969 Phase 0/1) adds
a closed ASCII->UTF-8 fallback table -- ``+/-``, ``ug``/``micro``,
``degrees C``, ``Ohm``, ``Angstrom``, ``micrometer``/``micron``, ``1e3``
scientific notation -- each a *symbol respelling*, not a unit conversion,
so none of these trips the "never convert the paper's unit" carve-out.
v2 also tightens three rules that produced false positives/negatives in
the audit: the proportionality tilde (`E_g ~ 1/W` is not approximation),
the caret rule (`2^N` is a letter superscript, which canon keeps ASCII --
only *digit* and ``+``/``-`` sub/superscripts convert to Unicode), and
`ascii-minus-exponent` (a corpus dry run found it firing on chemical/
material nomenclature -- `Fe-ZSM-5`, `MOF-74`, `UiO-66`, `sub-10-nm` --
146 of 149 corpus rewrites were this false positive; it now fires only
when the token immediately left of the hyphen is a standalone member of
`_ACCEPTED_DENOMINATORS`, the same closed unit-symbol allowlist the
two-denominator-solidus rule uses).

**Canon v3** adds two more mechanically-safe rewrites and one lint-only
detector, all found by the same corpus dry-run process: `hyphen-numeric-
range` (an ASCII hyphen joining two bare numbers immediately followed by
a unit -- `300-800 mg/g` -> `300–800 mg/g`; canon's numeric-range row
wants an unspaced en dash, unenforced until now) and `ascii-x-multiplier`
(`1.61x` -> `1.61×`) are safe to auto-rewrite -- a corpus dry run found
zero false positives once each rule's neighbour-hyphen/letter guard was
added (see each regex's docstring below). `formula-ascii-subscript`
(`C60` -> `C₆₀`) is **not** safe to auto-rewrite: the same "element
symbol immediately followed by digits" signature that catches genuine
stoichiometry (`C60`, `N2`, `Fe3O4`, `Cu3(HHTP)2`) also catches, with no
regex-visible distinction, crown-ether/cryptand nomenclature that reuses
`C` for "crown" (`DB18C6`, `15C5`, `B12C4`), DFT-functional names
(`B3LYP`, `M06-2X`), a benchmark-set name (`S22`), vitamin names
(`B9`/`B12`), alkyl/chain-length labels (`C10-DNTT`, `C2-C10`, `C8-
grafted`), point-group symmetry labels (`C4`), a non-stoichiometric
formula (`Cu2-xS`), and ASCII ionic-charge digits that want a
*superscript*, not a subscript (`Mg2+`, `Gd3+`). A corpus count of the
naive rewrite found roughly a third of matches in this second group --
so it stays `lint_notation`-only, per this module's advisory contract;
`normalize_notation` never touches it.

**Canon v3.1** closes the same defect in the four remaining members of
the ASCII->UTF-8 family. `ascii-minus-exponent` had been read as a
one-off, but the 2026-08-20 corpus re-run showed its shape repeated
wherever a rule converts a unit *name* to a unit *symbol* without
checking that a numerical value precedes it -- SI writes a symbol with a
value and the name in words. `ascii-plusminus` was the damaging one: with
no right-hand numeral guard it consumed an oxidation state
(`Zn2+-sensing` -> `Zn2±sensing`), 2 of its 4 corpus fires. `ascii-
micrometre` was 5 right : 5 wrong (`micron-scale` -> `µm-scale`, `ten
micrometres` -> `ten µm`); `ascii-micro` rewrote a sentence-opening
`Microsecond` into `µs`. All four now share `_NUMERAL_LEFT`. The same
pass fixed a partial-application bug in `ascii-degrees`, whose
plural-only `deg(?:rees)?` left `1 degree C/min` ASCII while converting
`60 degrees C` in the same sentence -- a rule that rewrites some
occurrences of a unit must rewrite all of them. `_OHM_RE` and
`_ANGSTROM_RE` deliberately keep no numeral guard: an SI prefix
intervenes (`40 kOhm`) and `per angstrom` is a correct unqualified use.

:func:`normalize_notation` is the deterministic counterpart: it applies
only the classes of fix that are mechanically unambiguous (the ASCII->
UTF-8 respelling table, digit grouping, ASCII multiplication, E-notation,
digit-only caret/minus exponents, simple `$_{60}$`/`$^{2}$` TeX
fragments, a missing terminal period) and leaves judgment calls --
`two-denominator-solidus`, `over-long`, `multi-assertion`, anything in
`sentence_lint` -- untouched. It exists because the corpus's first
normalization pass was three agents hand-interpreting this same canon
three different ways.

**Sequencing constraint for a corpus-wide run:** normalizing a sentence
changes it, and the sentence is part of `pub_id`'s hash input -- so a
corpus-wide `normalize_notation` pass must be followed by recomputing
`pub_id` for every touched hub, and *then* a fresh duplicate scan.
Normalizing `10^4` -> `10⁴` can make two previously-distinct titles
identical without collapsing their *already-stored* `pub_id`s; only a
rescan after the pass catches the newly-created duplicate.

**2026-08-20 numeric-value policy** adds `range-unit-repeated`, mechanically
safe and auto-rewritten like `hyphen-numeric-range`/`ascii-x-multiplier`: a
range's unit belongs once, after the second endpoint (`9-12 GPa`), not
after both (`9 GPa-12 GPa`). Structurally disjoint from `hyphen-numeric-
range` -- that rule requires the two numbers dash-adjacent with nothing
between them, this one requires a unit token between the first number and
the dash -- so a given range only ever trips one of the two.
`precis-notation-canon.md` carries the two new form rules this policy also
adds (the typical-plus-range shape, unit placement). The *authoring*
judgment of range vs. typical-plus-range vs. bare point is not a notation
question (this module has no source access to check it), so it lives in
`sentence_lint.py`'s advisory-only `mixed-point-range` plus
`precis-taproot-mint-help.md`'s numeric-value policy section.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import lru_cache
from importlib import resources

__all__ = ["lint_notation", "normalize_notation"]

#: Single-symbol denominators the "solidus is fine" rule (canon table,
#: "single denominator" row) accepts unqualified -- `S/cm`, `mA/µm`,
#: `dI/dV`, `mV/dec` must never warn. Compared case-sensitively after
#: stripping a trailing UTF-8 superscript/`²`/`³`. Also reused (below) as
#: the standalone-unit allowlist for `ascii-minus-exponent`, so both rules
#: share one canon-defined set of "these are units" symbols.
_ACCEPTED_DENOMINATORS: frozenset[str] = frozenset(
    {
        "cm",
        "mm",
        "nm",
        "pm",
        "um",
        "µm",
        "μm",
        "m",
        "km",
        "s",
        "ms",
        "us",
        "µs",
        "μs",
        "ns",
        "ps",
        "fs",
        "g",
        "kg",
        "mg",
        "ug",
        "µg",
        "μg",
        "K",
        "V",
        "mV",
        "kV",
        "A",
        "mA",
        "µA",
        "μA",
        "uA",
        "nA",
        "W",
        "mW",
        "kW",
        "J",
        "mJ",
        "eV",
        "meV",
        "keV",
        "MeV",
        "Hz",
        "kHz",
        "MHz",
        "GHz",
        "THz",
        "mol",
        "mmol",
        "L",
        "mL",
        "µL",
        "μL",
        "uL",
        "dec",
        "decade",
        "Pa",
        "kPa",
        "MPa",
        "GPa",
        "N",
        "C",
        "F",
        "T",
        "bar",
        "min",
        "h",
        "hr",
        "day",
        "yr",
        "px",
        "bit",
        "B",
        "atom",
        "cycle",
        "sr",
        "rad",
        "Ω",
        "ohm",
        "S",
        # `M-1` (molar, e.g. rate constants in `M⁻¹ s⁻¹`) -- genuinely
        # missing from the unit table; added for `ascii-minus-exponent`.
        "M",
    }
)

#: UTF-8 superscript digits -- stripped off the *tail* of a denominator
#: before the accepted-set lookup (e.g. a trailing power like `cm³`).
_SUPERSCRIPT_DIGITS = "⁰¹²³⁴⁵⁶⁷⁸⁹"

#: Trailing UTF-8 superscript digits/exponent chars stripped from a
#: denominator before the accepted-set lookup (`cm²/Vs` -> strip `²` from
#: the *numerator* text separately -- here it's for a denominator that
#: itself carries a trailing power, e.g. `.../cm³`).
_SUPERSCRIPT_TAIL_RE = re.compile(f"[{_SUPERSCRIPT_DIGITS}]+$")

#: A letter-run following a `/` -- the candidate denominator to classify.
_DENOMINATOR_RUN_RE = re.compile(f"/([A-Za-zµμΩ]+[{_SUPERSCRIPT_DIGITS}]*)")

#: A def2 basis-set name after a method/basis solidus is nomenclature,
#: not a unit. Inspect the complete name: the denominator scanner only
#: captures `def`, losing the digits and hyphen that establish its meaning.
_DEF2_BASIS_RE = re.compile(r"def2-(?:SVP|SV\(P\)|[TQ]ZVPP?D?)(?![\w-])")

#: A differential-quotient denominator (`dI/dV`, `dR/dT`, ...) -- physics
#: shorthand where `d<Symbol>` is half of a derivative, not a compound
#: unit; the ambiguity the two-denominator rule guards against (two units
#: bundled on one solidus) doesn't apply here, so it's a carve-out on top
#: of the accepted-unit set rather than an entry in it.
_DIFFERENTIAL_DENOMINATOR_RE = re.compile(r"^d[A-Z]$")

#: An all-caps acronym run immediately left of a `/` (gr722272): with an
#: all-caps run right of the slash too, the solidus joins two *named
#: methods* (`CBMC/CFCMC`, `DFT/MD`, `MD/MC`) -- a name pair as printed,
#: not a value over a denominator, so the two-denominator ambiguity (which
#: factor moves under the exponent) never arises. Real units fail this on
#: the left side: `cm²/Vs` has lowercase letters before the slash, and the
#: accepted-denominator check above already clears `S/cm`-style pairs.
_ACRONYM_LEFT_OF_SOLIDUS_RE = re.compile(r"(?<![A-Za-z])[A-Z]{2,}$")

#: One formula unit: an element symbol, optionally followed by
#: stoichiometric digits (`Pd`, `Ni5`).
_FORMULA_UNIT_RE = re.compile(r"[A-Z][a-z]?(?:\d+)?")


def _is_chemistry_run(run: str) -> bool:
    """A chemical-formula run (`PdH`, `LaNi5`, `Fe3O4`): the whole run is
    element symbols with stoichiometric digits and nothing else — every
    Miller-index surface (`Pd(111)`) starts with one. Composed against
    the shared :data:`_ELEMENT_SYMBOLS` table, whose Bi bound is the
    corpus dry run's, so a post-Bi formula run would still warn (nothing
    in the corpus needs it today). A coincidental unit spelled from
    element symbols is not protected — the accepted-unit set is checked
    first — but no unit table entry is."""
    pieces = _FORMULA_UNIT_RE.findall(run)
    return (
        bool(pieces)
        and "".join(pieces) == run
        and all(piece.rstrip("0123456789") in _ELEMENT_SYMBOLS for piece in pieces)
    )


_DIGIT_GROUPING_RE = re.compile(r"\d,\d{3}(?!\d)")
_ASCII_MULT_RE = re.compile(r"\d\s*x\s*10")

#: `~` before a numeral, digit run NOT immediately followed by `/` --
#: `~19` (approximation) fires, `~ 1/W` (proportionality -- an expression,
#: not a bare quantity, on the right) does not. Canon: "`~` is overloaded"
#: (me691969 Phase 0). A second
#: carve-out lives in `lint_notation`: a `~<digits>` whose left neighbour
#: names an addressable thing is a section/chunk selector, exempt via
#: `_is_tilde_selector_base` (gr674776).
_TILDE_APPROX_RE = re.compile(r"~\s*\d+(?!\s*/)")

#: The whitespace-delimited token immediately left of a `~` -- the
#: candidate selector base. `\s*$` is the optional gap between the token
#: and the `~` (`slug~14`, `slug ~14`).
_TILDE_LEFT_TOKEN_RE = re.compile(r"(\S+)\s*$")

#: Prose punctuation stripped off a candidate token's edges before the
#: selector-base checks (`(see remember~14)`, `"soul" ~2`). `:` is NOT
#: in the strip set: `Size: ~19` is a colon-terminated prose label, not a
#: `kind:id` ref.
_TILDE_TOKEN_STRIP = ".,;!?()[]{}\"'`*_<>"

#: A `kind:id` ref token (`paper:acheson26`, `memory:6184`,
#: `skill:soul`, `main::<qualname>`): a lowercase kind word, one or two
#: colons, then a non-space id. `Size:` fails (empty id), so a prose
#: label never exempts `Size: ~19`.
_KIND_ID_REF_RE = re.compile(r"[a-z][a-z0-9-]*::?\S+")

#: Mirror the numeric chunk and bare cite-key forms in
#: `precis.utils.mentions.BARE_PAPER_PATTERN` for the standalone linter.
#: Two-letter stems need a glued selector to disambiguate prose like `ml22`.
_PAPER_SLUG_RE = re.compile(r"[a-z]{3,}[0-9]{2}[a-z]?")
_SHORT_PAPER_SLUG_RE = re.compile(r"[a-z]{2}[0-9]{2}[a-z]?")
_GLUED_CHUNK_RE = re.compile(r"~[0-9]+(?:\.\.[0-9]+)?(?![\w-])")

#: Mirror the canonical DOCDB shape in `precis.patent.slug._DOCDB_RE`.
_PATENT_SLUG_RE = re.compile(r"[a-z]{2}\d+[a-z]\d?")

#: Skill-slug shape (`precis-quest-help`, `soul`, `remember`) -- the
#: `_SLUG_RE` / `_SKILL_ID_RE` grammar of `precis.handlers.skill`. Shape
#: alone cannot exempt (`near` is slug-shaped too); it only gates the
#: corpus probe in `_is_tilde_selector_base`.
_SLUG_SHAPE_RE = re.compile(r"[a-z0-9][a-z0-9-]*")

#: "Does this slug name a served skill?" -- `precis.handlers.skill`
#: registers `skill_exists` at import (the same seam
#: `precis.store._refs_ops.set_skill_probe` uses: taproot must not reach
#: up to the handlers layer). The probe also answers for plugin-
#: contributed slugs; unset, `_skill_slugs` reads the packaged corpus.
_SKILL_SLUG_PROBE: Callable[[str], bool] | None = None


def set_skill_slug_probe(probe: Callable[[str], bool] | None) -> None:
    """Register the skill-slug predicate the `~N` selector carve-out uses."""
    global _SKILL_SLUG_PROBE
    _SKILL_SLUG_PROBE = probe


def is_served_skill_slug(token: str) -> bool:
    """Whether ``token`` names a skill this build serves.

    The same probe the `~N` carve-out consults (plugin slugs included),
    with the packaged-corpus fallback when the probe was never
    registered. ``precis.runtime.dispatch`` uses this for kindless-get
    inference (gr676949) — taproot answers so the runtime need not reach
    up to the handlers layer.
    """
    if _SKILL_SLUG_PROBE is not None:
        return _SKILL_SLUG_PROBE(token)
    return token in _skill_slugs()


@lru_cache(maxsize=1)
def _skill_slugs() -> frozenset[str]:
    """Slugs of the skills shipped under ``precis.data.skills`` -- the
    offline fallback for ``_SKILL_SLUG_PROBE``, walking the corpus the
    same way ``precis.utils.skill_common.walk_skill_root`` does (minus the
    plugin roots, which only the probe sees)."""
    try:
        root = resources.files("precis.data.skills")
    except (ModuleNotFoundError, FileNotFoundError):
        return frozenset()
    out: set[str] = set()
    stack = [root]
    while stack:
        for entry in stack.pop().iterdir():
            name = entry.name
            if name.startswith("__"):
                continue
            if entry.is_dir():
                stack.append(entry)
                continue
            if not name.endswith(".md"):
                continue
            stem = name[:-3]
            if _SLUG_SHAPE_RE.fullmatch(stem):
                out.add(stem)
    return frozenset(out)


#: Handle shape (``me674763``, ``pc38``, ``pr592588``) for the standalone
#: load. ``scripts/memory-lint`` check 16 runs this module from a bare
#: copy under a throwaway ``src/`` where ``precis.utils`` does not exist
#: (``tests/test_memory_lint.py`` builds exactly that), so the registry's
#: parser is reached lazily in :func:`_handle_is_well_formed` and this
#: shape stands in when it cannot be imported. A module-level
#: ``precis.utils`` import made that load fail silently and the whole
#: notation check print nothing (release/r313 gate red, 2026-11-14).
_HANDLE_SHAPE_RE = re.compile(r"[a-z]{2,3}[0-9]+")


def _handle_is_well_formed(token: str) -> bool:
    """``precis.utils.handle_registry.is_well_formed`` when the registry
    is importable, else the handle shape alone (standalone load)."""
    try:
        from precis.utils import handle_registry
    except Exception:  # pragma: no cover - the memory-lint standalone copy
        return _HANDLE_SHAPE_RE.fullmatch(token) is not None
    return handle_registry.is_well_formed(token)


def _is_tilde_selector_base(token: str, *, glued_chunk: bool) -> bool:
    """Whether ``token`` names something a ``~<digits>`` selector hangs off.

    A `~N` directly right of an addressable thing is a section/chunk
    selector, not approximation (gr674776): a handle (``me674763~2``,
    ``pr592588 ~124``), a ``kind:id`` ref (``paper:acheson26~12``), a paper
    or patent slug, or a skill slug (``precis-quest-help~14``, ``soul ~2``).
    Patent slugs and two-letter paper stems require a glued chunk selector.
    Other bases allow a space before the tilde. Anything else still warns: punctuation
    alone (``Size: ~19``, ``- ~19``), a math symbol (``E_g ~5``,
    ``x ~5``), and ordinary prose (``near ~19`` -- slug-shaped, but no
    such skill).
    """
    if _handle_is_well_formed(token):
        return True
    if (
        _KIND_ID_REF_RE.fullmatch(token)
        or _PAPER_SLUG_RE.fullmatch(token)
        or (
            glued_chunk
            and (
                _SHORT_PAPER_SLUG_RE.fullmatch(token)
                or _PATENT_SLUG_RE.fullmatch(token)
            )
        )
    ):
        return True
    if not _SLUG_SHAPE_RE.fullmatch(token):
        return False
    if _SKILL_SLUG_PROBE is not None:
        return _SKILL_SLUG_PROBE(token)
    return token in _skill_slugs()


#: Unit-symbol alternation for the negative-exponent rule below --
#: `_ACCEPTED_DENOMINATORS` sorted longest-first so e.g. `MeV` wins over a
#: shorter same-prefix alternative tried at the same start position.
_UNIT_TOKEN_ALT = "|".join(
    re.escape(u) for u in sorted(_ACCEPTED_DENOMINATORS, key=len, reverse=True)
)

#: `ascii-minus-exponent`: an accepted unit symbol, standalone (the
#: negative lookbehind means not itself the tail of a longer letter run --
#: so `M` in `ZSM-5` never matches even though `M` is itself an accepted
#: unit, because it's preceded by `S`), immediately left of `-<digits>`,
#: optionally through a caret (`V^-1`). Shared by `lint_notation`'s
#: detector and `normalize_notation`'s rewriter (below) so they can't
#: drift apart -- a match found by this regex IS, by construction, a real
#: negative exponent, never a compound/series-name hyphen (`Fe-ZSM-5`,
#: `MOF-74`, `UiO-66`, `HKUST-1`, `sub-10-nm`). The trailing negative
#: lookahead `(?!\s?(?P=unit)\b)` (2026-08-20) excludes the other real
#: collision this shape has with a unit symbol immediately left of a
#: hyphen: `9 GPa-12 GPa` reads as `9 GPa⁻¹² GPa` under the exponent
#: reading, which is nonsensical -- the same unit symbol repeating right
#: after the digits is `range-unit-repeated`'s shape, not an exponent, so
#: this rule stands down and lets that one fire instead.
#: Zero is not a negative power: `cycle-0` is an ordinal label, and
#: rewriting it would corrupt prose. Bare `K-12` is also ambiguous with
#: the conventional E. coli strain designation, so preserve it; an
#: explicit caret (`K^-12`) still unambiguously requests an exponent.
#: An article directly before the bare form marks a name, not a unit
#: (gr695731): `the km-8 taxonomy set` is an eval-set id, `an N-6-ZGNR
#: edge` a ribbon label, and SI writes a unit symbol after a value or
#: another unit, never after an article. A 2026-11-21 dry run over memory
#: and finding bodies found only names behind an article and no real
#: exponent. `a` is matched lowercase only, since `2 A cm-2` is amperes;
#: the caret form (`the V^-1 term`) stays an exponent, as with `K^-12`.
_NO_ARTICLE_LEFT = r"(?<!\b[Tt]he )(?<!\b[Aa]n )(?<!\ba )"
_ASCII_MINUS_EXP_RE = re.compile(
    rf"(?<![A-Za-zµμΩ])(?!K-12\b)(?:{_NO_ARTICLE_LEFT}|(?=[^\W\d]+\^))"
    rf"(?P<unit>{_UNIT_TOKEN_ALT})"
    rf"\^?-(?!0+\b)(\d+)\b(?!\s?(?P=unit)\b)"
)

#: A caret followed by an uppercase letter is a letter superscript
#: (`2^N`) -- canon keeps these ASCII (no Unicode subscript `d`/`g`, no
#: consistent modifier-superscript rendering), so it is exempt from the
#: caret-exponent warning. `10^5`, `cm^2`, `V^-1` (digit or `+`/`-` after
#: the caret) still fire.
_CARET_EXPONENT_RE = re.compile(r"\^(?![A-Z])")

# ── canon v2: ASCII -> UTF-8 symbol-respelling table ────────────────────
# Each of these is a spelling fix, not a unit conversion -- explicitly
# exempt from the "never convert the paper's unit" carve-out (canon v2,
# me691969 Phase 0).

#: A numeral immediately left of a spelled-out unit name, with an optional
#: single space or hyphen between. SI writes a unit *symbol* with a
#: numerical value and the unit *name* in words, so `50 micrometres` ->
#: `50 µm` is a respelling but `micron-scale particles` -> `µm-scale
#: particles` is not -- there is no value for the symbol to qualify. A
#: corpus dry run (2026-08-20) found every unqualified name->symbol rule
#: firing on adjectival prose: `micron-scale`, `micrometre-dimension`,
#: `nanometer to micrometer scale`, `ten micrometres`, and a sentence-
#: opening `Microsecond` rewritten to `µs`. That is the same defect shape
#: as the pre-`_ACCEPTED_DENOMINATORS` `ascii-minus-exponent` rule, one
#: family over: a rule that reads a *pattern* where it must read a *role*.
#: `_OHM_RE` and `_ANGSTROM_RE` deliberately do NOT take this guard -- an
#: SI prefix intervenes (`40 kOhm`) and `per angstrom` is a correct
#: unqualified use; both were inspected at 12/12 and 17/17 correct.
_NUMERAL_LEFT = r"(?P<num>\d)(?P<sep>\s?-?\s?)"

#: Tolerance `±` needs a numeral on BOTH sides. Without the right-hand
#: guard this fires on an oxidation state followed by a hyphenated
#: compound adjective and destroys it: `Zn2+-sensing` -> `Zn2±sensing`,
#: `Ni2+-binding` -> `Ni2±binding` (2 of its 4 corpus fires, 2026-08-20).
#: `Zn2±sensing` is not a notation variant of the input, it is a different
#: and meaningless string -- and it would have been signed into an artifact.
_PLUSMINUS_RE = re.compile(r"(?<=\d)(\s?)(?:\+/-|\+-)(\s?)(?=\d)")

#: `ug` reading as a mass unit -- preceded by a digit (with optional
#: space), or immediately followed by `/` (`ug/mL`). Word-bounded so it
#: never matches inside an ordinary word (`bug`, `plug`).
_UG_UNIT_RE = re.compile(r"\d\s?ug\b|\bug/")

#: `micro` spelled out as an SI prefix in front of a recognised unit word
#: -- deliberately narrow (a fixed unit-word list) so it does not fire on
#: `microscopy`/`microscope`/`microstructure`/`microorganism`, none of
#: which are a prefix+unit compound.
_MICRO_PREFIX_RE = re.compile(
    _NUMERAL_LEFT + r"micro(?P<unit>"
    r"molar|watts?|amperes?|amps?|volts?|grams?|liters?|litres?|"
    r"seconds?|farads?|henr(?:y|ies)|siemens|newtons?|pascals?|joules?"
    r")\b",
    re.IGNORECASE,
)

#: `rees?` (not `rees`) so the SINGULAR `1 degree C` matches. The plural-
#: only alternation silently half-converted `80 to 60 degrees C at 1
#: degree C/min` -- the first occurrence became `°C`, the second stayed
#: ASCII, leaving two spellings of one unit in one sentence, which is
#: worse than either input. A rule that rewrites some occurrences of a
#: unit must rewrite all of them.
_DEGREES_C_RE = re.compile(_NUMERAL_LEFT + r"deg(?:rees?)?\.?\s?C\b")

_OHM_RE = re.compile(r"\b([kM]?)([Oo]hm)s?\b")

_ANGSTROM_RE = re.compile(r"\bÅngströms?\b|\bAngstroms?\b", re.IGNORECASE)

_MICROMETRE_WORD_RE = re.compile(
    _NUMERAL_LEFT + r"(?:micromet(?:er|re)s?|microns?)\b", re.IGNORECASE
)
#: `um` reading as a length unit -- same preceded-by-digit / followed-by-
#: `/` guard as `_UG_UNIT_RE`, so `album`/`forum`/`vacuum` never match.
_UM_UNIT_RE = re.compile(r"\d\s?um\b|\bum/")

#: Scientific E-notation -- `1e3`, `4.6E-6`. Digit required immediately
#: before `e`/`E` so this never fires on an ordinary word. The leading
#: `(?![0-9a-fA-F]{7,}+(?![.+-]?\d))` keeps a hex revision hash out
#: (gr674576): precis prints a `skill rev <sha8>` on every whole-skill
#: serve and agents cite it back (`rev 6e521678`), and a sha of the
#: `<digits>e<digits>` shape is regex-identical to E-notation -- the only
#: tell is that a 7+-char all-hex run is an identifier, not a quantity
#: (the `old-sha` audit's `_SHA` uses the same 7-char floor as git's
#: short sha). The exemption is a *complete* hex token: the possessive
#: `+` pins the run to its maximal extent (a plain `{7,}` could back off
#: mid-token), and `(?![.+-]?\d)` refuses a numeric tail -- a `.`, `+` or
#: `-` followed by a digit is a fraction or a signed exponent
#: (`123456e-6`, `1234567.6e-6`), never part of a hash, so those still
#: warn. Below the floor a bare `123e45` keeps firing too -- six chars is
#: neither a git abbreviation nor a sane mantissa+exponent. Matters
#: doubly here because `normalize_notation` shares this pattern: an
#: unguarded match did not merely lint `6e521678`, it rewrote it to
#: `6×10⁵²¹⁶⁷⁸`.
_E_NOTATION_RE = re.compile(
    r"\b(?![0-9a-fA-F]{7,}+(?![.+-]?\d))(\d+(?:\.\d+)?)[eE]([+-]?\d+)\b"
)

#: `≈`-spacing: a "symbol" is a single letter/Greek letter, or an
#: identifier with a subscript underscore (`E_b`, `ΔG_aq`) or Unicode
#: subscripts (`f₀`, `xₙ`)
#: -- deliberately narrow so ordinary words ("reaches", "near") never
#: match (they have no underscore and are rarely a single letter).
_APPROX_SYMBOL_RE = re.compile(
    r"[A-Za-zΑ-Ωα-ω](?:[A-Za-zΑ-Ωα-ω0-9]*"
    r"(?:_[A-Za-z0-9]+|[₀-₉ₐ-ₜᵢ-ᵪ]+))?"
)
_APPROX_TOKEN_RE = re.compile(r"[^\s]+$")
#: A computed expression on the left of `≈` (`exp(8.12)`, `x[0]`): a
#: closed call/index token is a relation operand, same as a symbol.
_APPROX_EXPR_RE = re.compile(r"^[A-Za-zΑ-Ωα-ωΔδ_][A-Za-z0-9_]*[(\[].*[)\]]$")


def _is_approx_lhs(token: str) -> bool:
    return bool(_APPROX_SYMBOL_RE.fullmatch(token) or _APPROX_EXPR_RE.match(token))


def _approx_operand(text: str) -> str:
    """The operand ending at ``text``'s last non-space character.

    A closed bracket group takes the call name before it, so ``exp(a + b)``
    and ``ΔE=exp( 8.12)`` each yield the whole call; grouping parens with no
    name, as in ``(exp(8.12))``, are judged by their inside. Anything else
    falls back to the last whitespace-delimited token.
    """
    s = text.rstrip()
    if not s or s[-1] not in ")]":
        tm = _APPROX_TOKEN_RE.search(s)
        return tm.group(0) if tm else ""
    depth = 0
    for j in range(len(s) - 1, -1, -1):
        if s[j] in ")]":
            depth += 1
        elif s[j] in "([":
            depth -= 1
            if depth == 0:
                break
    else:
        return ""
    k = j
    while k > 0 and (s[k - 1].isalnum() or s[k - 1] == "_"):
        k -= 1
    if k == j:
        return _approx_operand(s[j + 1 : -1])
    return s[k:]


# ── canon v3: numeric-range dash, ASCII multiplier, formula subscript ───

#: `hyphen-numeric-range`: two bare numbers joined by an ASCII hyphen,
#: immediately (optionally through one space) followed by a unit-ish
#: token -- `300-800 mg/g`, `10-20 Mt`, `0.7-0.9`. Four guards keep
#: nomenclature hyphens out, each found by a corpus dry run:
#: `(?<![-\w.])` before the first number excludes a hyphen, word
#: character or dot immediately to its left, so a *named-method* hyphen
#: (`M06-2X`, a DFT functional) never fires (the `06` would otherwise
#: read as the left half of a range), neither does a mid-chain member of
#: a longer hyphenated run, and neither does a hyphen inside a model/
#: package identifier (`qwen3.6-27b-q8_0`, `model_6-27b`, `模型6-27b`) --
#: blocking dots keeps the matcher from restarting after an identifier's
#: decimal point while still accepting a standalone decimal range
#: (`0.7-0.9 mg`); `(?!-\d)` after the second number excludes a
#: `-<digit>` immediately to its right, so a three-way nomenclature chain
#: (`5-8-5`, a Stone-Wales defect label) never fires on either of its two
#: hyphens. Compound/series names (`Fe-ZSM-5`, `UiO-66`, `MIL-101`,
#: `HKUST-1`) already fail to match because they never have a digit on
#: *both* sides of the relevant hyphen. `10-100x` (a ratio range) still
#: fires -- `x` is itself a unit-ish token here -- correctly, per canon.
#: A fourth guard, `(?![3-6]-\d{2,3}G(?![A-Za-z]))`, excludes a Pople
#: basis set (`3-21G`, `4-31G`, `6-31G`, `6-311G(d,p)`) -- the same class
#: of nomenclature hyphen as `M06-2X`, missed when the first three were
#: derived. It matches the *whole* Pople shape rather than just the
#: trailing `G`, because a bare `G` guard also suppressed a real range:
#: the 2026-08-31 dry run (119,279 corpus sentences) turned up
#: `24-25G` of memory, which must keep firing. Hence the leading
#: `[3-6]` (a Pople set names 3-6 core primitives) and the 2-3 digit
#: valence group. A range before a G-*unit* (`5-10 GPa`, `1-2 Gt`) was
#: never at risk: those have a space, and their `G` is followed by a
#: letter. The decorated forms (`6-311++G`, `6-31+G*`) never matched in
#: the first place -- a `+` fails the unit-ish lookahead. Matters doubly
#: because `normalize_notation` shares this pattern: an unguarded match
#: does not merely lint, it rewrites `6-311G` to `6–311G` and corrupts
#: the basis set.
_HYPHEN_NUMERIC_RANGE_RE = re.compile(
    r"(?<![-\w.])(?![3-6]-\d{2,3}G(?![A-Za-z]))"
    r"(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)(?!-\d)(?=\s?[A-Za-zµ°%])"
)

#: `ascii-x-multiplier`: a bare ASCII `x` immediately after a digit run
#: that starts at a word boundary -- `1.61x`, `4-8x`, `100x`. The
#: leading `\b` means the digit run must start at the beginning of a
#: word: a ref-handle range like `pa4249x` (pa42490 to pa42499) has its
#: digits glued to the handle prefix (`pa`, `pc`, `fi`, `me`, `td`,
#: `gr`, ...), and between two word characters no boundary sits, so the
#: range never fires (gr694538). The trailing `\b` means a grid-style
#: label like `2x2` never fires either (`x` is followed by another
#: digit, so no word boundary sits between them). The digit run is
#: captured so `normalize_notation` can rewrite only the `x`. A slice or
#: board label is a name, not a multiplier: `Slice 1x` (lookbehind) and
#: `the 2x board` (lookahead) are exempt, since rewriting would rename it.
_ASCII_X_MULT_RE = re.compile(r"(?<!(?i:slice) )\b(\d+)x\b(?!\s+(?i:board))")

#: `range-unit-repeated` (2026-08-20 numeric-value policy): a unit
#: written after BOTH endpoints of a range -- `9 GPa-12 GPa`, `9 GPa-12
#: GPa` -- instead of once, after the second endpoint (`9-12 GPa`). Fires
#: regardless of dash char (`-`/`–`): the defect is the duplicated unit,
#: not the dash spelling, which `hyphen-numeric-range` already governs
#: separately and on a structurally disjoint shape (that rule requires
#: the two numbers to be dash-adjacent with nothing between; this one
#: requires a unit token *between* the first number and the dash, so the
#: two never double-fire on the same span). The same `(?<![-\w.])` guard
#: as `hyphen-numeric-range` keeps a named-method hyphen (`M06-2X`) and
#: an identifier's word-char/dot-adjacent digits (`model_4b-4b`) from
#: reading as a range endpoint. `(?P=unit)` requires an exact repeat of
#: the first unit's text, so `9 GPa-12 kPa` (a genuine unit change, not
#: a duplication) never fires.
#:
#: The leading negative lookahead (gr720667) excludes an electronic-orbital
#: label joined to its own repeat -- `4s–4s`, `3d–3d`, `4s²–4s²`. There
#: the digit+letter is ONE name (principal quantum number + orbital
#: letter, optionally carrying a superscript occupancy), not a value+unit
#: pair: the `s` is never seconds, and rewriting to `4–4 s` corrupts the
#: chemistry. Only superscript occupancy digits may follow the letter;
#: anything else (`4fs`, `2ps`, `s⁻¹`, `dB`) is a genuine unit whose
#: repeated range still fires (td732122). The guard anchors to a SINGLE
#: digit (principal quantum numbers run 1-7), so a real unspaced unit
#: repeat on a multi-digit value (`12s-15s`) still fires; the canonically
#: spaced seconds form (`9 s-12 s`) never reaches the guard, since a space
#: between the value and the letter already rules out an orbital label.
#: The second label must repeat the first verbatim (`4s–4s`); two
#: different labels (`4s–5s`) are a genuine seconds range and still fire.
#: Two four-digit decade labels (`1930s–1950s`, gr779327) also keep both
#: suffixes. Require both values to end in zero and touch a bare `s`,
#: so spaced seconds and longer unit symbols still match.
_RANGE_UNIT_REPEATED_RE = re.compile(
    r"(?<![-\w.])"
    r"(?!(?P<orb>\d[spdf][¹²³⁴⁵⁶⁷⁸⁹⁰]*)\s?[–-]\s?(?P=orb)(?!\w))"
    r"(?![1-9][0-9]{2}0s\s?[–-]\s?[1-9][0-9]{2}0s(?![\w°%⁻/]))"
    r"(?P<num1>\d+(?:\.\d+)?)\s?"
    r"(?P<unit>[A-Za-zµ°Ω%][\w°Ω%⁻¹²³⁴⁵⁶⁷⁸⁹⁰/]*)"
    r"\s?[–-]\s?(?P<num2>\d+(?:\.\d+)?)\s?(?P=unit)\b"
)

#: `formula-ascii-subscript` (`lint_notation` only -- see module
#: docstring "canon v3" for why this is never auto-rewritten): a closed,
#: case-sensitive periodic-table symbol list, so a match requires a real
#: element spelling, not any letter. The list stops at Bi because the
#: corpus dry run found nothing past it -- the same bounded table also
#: backs the `two-denominator-solidus` carve-out (`_is_chemistry_run`),
#: so one extension serves both. `(?<![-A-Za-z])` before the symbol
#: keeps it from matching mid-acronym (the `S` in `ZSM-5` is preceded by
#: `Z`, so it's excluded even though `S` alone is a real symbol);
#: `(?![+-])` after the digits excludes the one *unambiguous* false-
#: positive family found in the dry run -- ASCII ionic-charge digits
#: (`Mg2+`, `Gd3+`), which want a superscript, not a subscript, so
#: flagging them under this code would misdirect a fix.
_ELEMENT_SYMBOLS: tuple[str, ...] = (
    "H", "He", "Li", "Be", "B", "C", "N", "O", "F", "Ne", "Na", "Mg", "Al", "Si", "P",
    "S", "Cl", "Ar", "K", "Ca", "Sc", "Ti", "V", "Cr", "Mn", "Fe", "Co", "Ni", "Cu",
    "Zn", "Ga", "Ge", "As", "Se", "Br", "Kr", "Rb", "Sr", "Y", "Zr", "Nb", "Mo", "Tc",
    "Ru", "Rh", "Pd", "Ag", "Cd", "In", "Sn", "Sb", "Te", "I", "Xe", "Cs", "Ba", "La",
    "Ce", "Pr", "Nd", "Pm", "Sm", "Eu", "Gd", "Tb", "Dy", "Ho", "Er", "Tm", "Yb", "Lu",
    "Hf", "Ta", "W", "Re", "Os", "Ir", "Pt", "Au", "Hg", "Tl", "Pb", "Bi",
)  # fmt: skip
_ELEMENT_ALT = "|".join(
    re.escape(e) for e in sorted(_ELEMENT_SYMBOLS, key=len, reverse=True)
)
_FORMULA_ASCII_SUBSCRIPT_RE = re.compile(
    rf"(?<![-A-Za-z])(?:{_ELEMENT_ALT})\d+(?![+-])"
)


_SUPERSCRIPT_DIGIT_MAP = str.maketrans("0123456789", _SUPERSCRIPT_DIGITS)

#: UTF-8 subscript digits -- used only by `normalize_notation`'s simple-TeX
#: rewrite (`$_{60}$` -> `₆₀`); `lint_notation` has no subscript rule (a
#: subscript-digit fragment like `C$_{60}$` is caught by `tex-residue`
#: instead, since the raw `$`/`\` presence is the load-bearing signal).
_SUBSCRIPT_DIGITS = "₀₁₂₃₄₅₆₇₈₉"
_SUBSCRIPT_DIGIT_MAP = str.maketrans("0123456789", _SUBSCRIPT_DIGITS)


def _format_superscript_exponent(exp: str) -> str:
    """Render an ASCII exponent (``'-6'``, ``'+3'``, ``'3'``) as UTF-8
    superscript digits, e.g. ``'-6'`` -> ``'⁻⁶'``."""
    sign = ""
    if exp and exp[0] in "+-":
        if exp[0] == "-":
            sign = "⁻"
        exp = exp[1:]
    return sign + exp.translate(_SUPERSCRIPT_DIGIT_MAP)


def _check_approx_spacing(sentence: str) -> tuple[int, int, str] | None:
    """Return offsets and a warning for the first mis-spaced ``≈``.

    Quantity context (nothing, or a non-symbol word, to the left) wants no
    space before the number: ``≈1 Å``. Relation context (a symbol -- single
    letter, subscripted identifier, or a computed call such as
    ``exp(8.12)`` -- immediately to the left) wants a space on both sides:
    ``n ≈ 10²²``, ``exp(8.12) ≈ 3400×``.
    """
    for i, ch in enumerate(sentence):
        if ch != "≈":
            continue
        before = sentence[:i]
        after = sentence[i + 1 :]
        token = _approx_operand(before)
        if before and not before[-1].isspace():
            if not _is_approx_lhs(token):
                continue  # 'word≈…' -- not a relation operand, not ours
            start = before.rindex(token)
            message = (
                "a binary relation with a symbol on the left wants a "
                "space on both sides of '≈' (e.g. 'n≈10²²' -> 'n ≈ 10²²')."
            )
        elif token and _is_approx_lhs(token):
            continue  # 'n ≈ 10²²' -- correct relation form; a missing
            # right space or end of line is tolerated
        else:
            after_stripped = after.lstrip()
            if after == after_stripped or not after_stripped[:1].isdigit():
                continue
            start = i
            message = (
                "'≈' modifying a bare "
                "quantity takes no space (e.g. '≈ 1 Å' -> '≈1 Å'); a space "
                "on both sides is only for a binary relation with a symbol "
                "on the left ('n ≈ 10²²')."
            )
        end = i + 1
        tail = after.lstrip()
        if tail:
            end = len(sentence) - len(tail) + len(tail.split(maxsplit=1)[0])
        return (
            start,
            end,
            f"approx-spacing: {sentence[start:end]!r} found -- {message}",
        )
    return None


def lint_notation(sentence: str) -> list[str]:
    """Return human-readable warnings about ``sentence``'s notation.

    Advisory only: never raises (any input, including ``""``, returns a
    list -- possibly empty), never rewrites ``sentence``. Each warning
    names the offending substring so a caller can fix it inline before
    mint/reword.
    """
    if not sentence:
        return []

    warnings: list[str] = []

    m = _CARET_EXPONENT_RE.search(sentence)
    if m:
        warnings.append(
            "caret-exponent: '^' found -- use a UTF-8 superscript "
            "(e.g. 'cm^2' -> 'cm²'), never a caret; a caret followed by an "
            "uppercase letter (e.g. '2^N') is a letter superscript, which "
            "canon keeps ASCII, and is exempt."
        )

    tex_hits = [ch for ch in ("$", "\\") if ch in sentence]
    if tex_hits:
        warnings.append(
            f"tex-residue: {'/'.join(tex_hits)!r} found -- claim sentences are "
            "plain text, never TeX fragments (e.g. 'C$_{60}$' -> 'C₆₀')."
        )

    m = _DIGIT_GROUPING_RE.search(sentence)
    if m:
        warnings.append(
            f"digit-grouping: {m.group(0)!r} found -- no grouping separators "
            "('4,600' -> '4600'); grouping is the single largest hash-splitter."
        )

    m = _ASCII_MULT_RE.search(sentence)
    if m:
        warnings.append(
            f"ascii-multiplication: {m.group(0)!r} found -- use '×' U+00D7, "
            "never 'x' (e.g. '4.6 x 10^-6' -> '4.6×10⁻⁶')."
        )

    for tm in _TILDE_APPROX_RE.finditer(sentence):
        left = _TILDE_LEFT_TOKEN_RE.search(sentence[: tm.start()])
        if left:
            raw_token = left.group(1)
            token = raw_token.strip(_TILDE_TOKEN_STRIP)
            glued_chunk = (
                left.end(1) == tm.start()
                and raw_token.endswith(token)
                and _GLUED_CHUNK_RE.match(sentence, tm.start()) is not None
            )
            if _is_tilde_selector_base(token, glued_chunk=glued_chunk):
                continue
        warnings.append(
            f"tilde-approximation: {tm.group(0)!r} found -- use '≈', not '~' "
            "(ambiguous between 'about' and 'of order')."
        )
        break

    m = _ASCII_MINUS_EXP_RE.search(sentence)
    if m:
        warnings.append(
            f"ascii-minus-exponent: {m.group(0)!r} found -- use '⁻' U+207B "
            "for a negative exponent (e.g. 's-1' -> 's⁻¹'); a nomenclature "
            "hyphen (e.g. '5-8-5', 'Fe-ZSM-5', 'MOF-74') is unaffected -- "
            "this only fires when a standalone accepted unit symbol "
            "immediately precedes the hyphen."
        )

    for dm in _DENOMINATOR_RUN_RE.finditer(sentence):
        if _DEF2_BASIS_RE.match(sentence, dm.start(1)):
            continue
        run = dm.group(1)
        if len(run) < 2:
            continue
        stripped = _SUPERSCRIPT_TAIL_RE.sub("", run)
        if stripped in _ACCEPTED_DENOMINATORS:
            continue
        if _DIFFERENTIAL_DENOMINATOR_RE.fullmatch(stripped):
            continue
        if _is_chemistry_run(stripped):
            continue
        if stripped.isupper() and _ACRONYM_LEFT_OF_SOLIDUS_RE.search(
            sentence[: dm.start()]
        ):
            continue  # '<ACRONYM>/<ACRONYM>' names two methods, not a unit
        warnings.append(
            f"two-denominator-solidus: '/{run}' found -- a solidus is fine "
            "for a single recognised unit ('mA/µm', 'S/cm') but ambiguous "
            "with two denominators ('cm²/Vs' -> 'cm² V⁻¹ s⁻¹'); a chemical "
            "formula or Miller-index facet ('PdH/Pd(111)') and a pair of "
            "all-caps named methods ('CBMC/CFCMC') are not units."
        )

    # ── canon v2: ASCII -> UTF-8 symbol respellings ─────────────────────

    m = _PLUSMINUS_RE.search(sentence)
    if m:
        warnings.append(
            f"ascii-plusminus: {m.group(0)!r} found -- use '±' U+00B1, "
            "never '+/-' or '+-' (e.g. '25 +/- 2 K' -> '25 ± 2 K')."
        )

    m = _UG_UNIT_RE.search(sentence) or _MICRO_PREFIX_RE.search(sentence)
    if m:
        warnings.append(
            f"ascii-micro: {m.group(0)!r} found -- use 'µ' U+00B5, never "
            "'ug' or spelled-out 'micro' as a prefix (e.g. '50 ug' -> "
            "'50 µg', 'micromolar' -> 'µM'); this is a symbol respelling, "
            "not a unit conversion."
        )

    m = _DEGREES_C_RE.search(sentence)
    if m:
        warnings.append(
            f"ascii-degrees: {m.group(0)!r} found -- use ' °C' (space + "
            "'°' U+00B0 + 'C'), never 'degrees C'/'deg C'/'degC' "
            "(e.g. '25 degrees C' -> '25 °C')."
        )

    m = _OHM_RE.search(sentence)
    if m:
        prefix = m.group(1)
        suggestion = f"{prefix}Ω" if prefix else "Ω"
        warnings.append(
            f"ascii-ohm: {m.group(0)!r} found -- use {suggestion!r} "
            "('Ω' U+03A9), never spelled-out 'Ohm'/'ohm' "
            "(e.g. 'kOhm' -> 'kΩ')."
        )

    m = _ANGSTROM_RE.search(sentence)
    if m:
        warnings.append(
            f"ascii-angstrom: {m.group(0)!r} found -- use 'Å' U+00C5, "
            "never spelled out 'Angstrom'/'Ångström'."
        )

    m = _MICROMETRE_WORD_RE.search(sentence) or _UM_UNIT_RE.search(sentence)
    if m:
        warnings.append(
            f"ascii-micrometre: {m.group(0)!r} found -- use 'µm', never "
            "'micrometer'/'micrometre'/'micron' spelled out, or 'um' as a "
            "unit (e.g. '500 um' -> '500 µm')."
        )

    m = _E_NOTATION_RE.search(sentence)
    if m:
        suggestion = f"{m.group(1)}×10{_format_superscript_exponent(m.group(2))}"
        warnings.append(
            f"e-notation: {m.group(0)!r} found -- use '×10' + a UTF-8 "
            "superscript, never scientific E-notation "
            f"(e.g. {m.group(0)!r} -> {suggestion!r})."
        )

    approx_warning = _check_approx_spacing(sentence)
    if approx_warning:
        warnings.append(approx_warning[2])

    # ── canon v3 ─────────────────────────────────────────────────────────

    m = _HYPHEN_NUMERIC_RANGE_RE.search(sentence)
    if m:
        warnings.append(
            f"hyphen-numeric-range: {m.group(0)!r} found -- use '–' U+2013 "
            "(en dash), unspaced, for a numeric range before a unit "
            "(e.g. '300-800 mg/g' -> '300–800 mg/g'); a nomenclature "
            "hyphen (e.g. 'Fe-ZSM-5', 'UiO-66') is unaffected -- this only "
            "fires when a digit sits on both sides of the hyphen."
        )

    m = _ASCII_X_MULT_RE.search(sentence)
    if m:
        warnings.append(
            f"ascii-x-multiplier: {m.group(0)!r} found -- use '×' U+00D7 "
            "for a multiplier directly after a digit, never 'x' "
            "(e.g. '4-8x acceleration' -> '4-8× acceleration')."
        )

    m = _RANGE_UNIT_REPEATED_RE.search(sentence)
    if m:
        warnings.append(
            f"range-unit-repeated: {m.group(0)!r} found -- state the unit "
            "once, after the second endpoint of a range, never after both "
            f"(e.g. '{m.group('num1')} {m.group('unit')}-{m.group('num2')} "
            f"{m.group('unit')}' -> '{m.group('num1')}–{m.group('num2')} "
            f"{m.group('unit')}')."
        )

    m = _FORMULA_ASCII_SUBSCRIPT_RE.search(sentence)
    if m:
        warnings.append(
            f"formula-ascii-subscript: {m.group(0)!r} found -- an element "
            "symbol immediately followed by ASCII digits may want a "
            "Unicode subscript (e.g. 'C60' -> 'C₆₀', 'NH3' -> 'NH₃'); "
            "check by hand -- this also matches non-stoichiometric digits "
            "(a chain-length label like 'C10-DNTT', a named method like "
            "'B3LYP', a crown-ether abbreviation like 'DB18C6'), which "
            "must NOT be subscripted, so this code is advisory only and "
            "`normalize_notation` never rewrites it."
        )

    return warnings


# ── normalize_notation: deterministic fixes, mechanically-unambiguous only ─
#
# Separate, narrower regexes from the lint ones above -- a lint pattern only
# has to prove *presence*, a normalize pattern has to capture exactly the
# span to rewrite without touching a neighbouring digit/word. Reused where
# the lint regex's groups already suffice (`_OHM_RE`, `_ANGSTROM_RE`,
# `_MICRO_PREFIX_RE`, `_DEGREES_C_RE`, `_MICROMETRE_WORD_RE`,
# `_E_NOTATION_RE`, `_PLUSMINUS_RE`, `_ASCII_MINUS_EXP_RE` -- the latter
# reused as-is, not just its groups, so the detector and the rewriter can
# never drift on which hyphens count as nomenclature); new ones where the
# lint version only proves presence (`caret-exponent`) or could consume a
# neighbouring digit it must leave alone (`ug`/`um` as a unit).

#: `ug`/`um` as a unit -- lookaround instead of `_UG_UNIT_RE`'s consuming
#: `\d`, so the match is exactly the letters to rewrite and never eats the
#: preceding digit.
_UG_UNIT_SUB_RE = re.compile(r"(?<=\d)\s?ug\b|\bug(?=/)")
_UM_UNIT_SUB_RE = re.compile(r"(?<=\d)\s?um\b|\bum(?=/)")

#: Full grouped-number span (`4,600`, `1,234,567`), not just the lint
#: existence-check's rightmost triplet.
_DIGIT_GROUPING_FULL_RE = re.compile(r"\d{1,3}(?:,\d{3})+")

#: Full mantissa before `x 10`, not just the lint check's single leading
#: digit -- `4.6 x 10` must rewrite to `4.6×10`, not lose the `4.`.
_ASCII_MULT_SUB_RE = re.compile(r"(\d+(?:\.\d+)?)\s*x\s*(10)")

#: A caret followed by a signed digit run -- letter superscripts (`2^N`)
#: never match `\d`, so canon's "letters stay ASCII" rule holds for free.
_CARET_DIGIT_SUB_RE = re.compile(r"\^([+-]?\d+)")

#: Simple TeX sub/superscript fragments only (`$_{60}$`, `$^{2}$`) -- a
#: `\mu_B$`-style fragment has no closed rewrite and is left for a human;
#: it still surfaces via `tex-residue` in `lint_notation`.
_TEX_SUBSCRIPT_SIMPLE_RE = re.compile(r"\$_\{(\d+)\}\$")
_TEX_SUPERSCRIPT_SIMPLE_RE = re.compile(r"\$\^\{(\d+)\}\$")

#: `micro<unit>` -> `µ<abbreviation>`. Keys are the same alternatives as
#: `_MICRO_PREFIX_RE`'s capture group, lowercased; extend both together.
_MICRO_UNIT_ABBREV: dict[str, str] = {
    "molar": "M",
    "watt": "W",
    "watts": "W",
    "ampere": "A",
    "amperes": "A",
    "amp": "A",
    "amps": "A",
    "volt": "V",
    "volts": "V",
    "gram": "g",
    "grams": "g",
    "liter": "L",
    "liters": "L",
    "litre": "L",
    "litres": "L",
    "second": "s",
    "seconds": "s",
    "farad": "F",
    "farads": "F",
    "henry": "H",
    "henries": "H",
    "siemens": "S",
    "newton": "N",
    "newtons": "N",
    "pascal": "Pa",
    "pascals": "Pa",
    "joule": "J",
    "joules": "J",
}


def _num_unit(m: re.Match[str], symbol: str) -> str:
    """Re-emit a `_NUMERAL_LEFT`-guarded match as value + separator +
    unit symbol.

    An empty separator becomes a space (canon separates a value from a
    unit symbol), while an explicit hyphen is preserved -- `1-µm colloids`
    is a compound adjective, not a spacing error.
    """
    sep = m.group("sep") or " "
    return f"{m.group('num')}{sep}{symbol}"


def _sub_micro_prefix(m: re.Match[str]) -> str:
    """`4 micromolar` -> `4 µM`, etc. -- unmapped unit words (never happens
    given `_MICRO_PREFIX_RE`'s closed alternation, but kept defensive)
    pass through unchanged rather than losing text."""
    abbrev = _MICRO_UNIT_ABBREV.get(m.group("unit").lower(), "")
    return _num_unit(m, f"µ{abbrev}") if abbrev else m.group(0)


def _apply(
    sentence: str,
    pattern: re.Pattern[str],
    repl: str | Callable[[re.Match[str]], str],
    code: str,
    applied: list[str],
) -> str:
    """Run one ``pattern.subn`` step; record ``code`` in ``applied`` iff it
    changed something. Shared plumbing for every rule in
    :func:`normalize_notation`."""
    new_sentence, n = pattern.subn(repl, sentence)
    if n:
        applied.append(code)
    return new_sentence


def normalize_notation(sentence: str) -> tuple[str, list[str]]:
    """Deterministically rewrite ``sentence`` to canon v2 notation, for the
    mechanically-unambiguous rule classes only.

    Returns ``(normalized_sentence, applied_codes)`` -- ``applied_codes``
    lists (in application order) which `lint_notation` codes this call
    actually fixed, e.g. ``["digit-grouping", "ascii-ohm"]``; empty if
    nothing changed. Pure and DB-free -- safe to run over a CSV dump
    outside any DB session.

    Applies: `digit-grouping`, `tex-residue` (simple ``$_{60}$``/``$^{2}$``
    forms only), `ascii-multiplication`, `e-notation`, `caret-exponent`
    (digit exponents only -- a letter superscript like ``2^N`` is left
    alone per canon), `ascii-minus-exponent`, `ascii-plusminus`,
    `ascii-micro`, `ascii-degrees`, `ascii-ohm`, `ascii-angstrom`,
    `ascii-micrometre`, `hyphen-numeric-range`, `ascii-x-multiplier`,
    `range-unit-repeated`, `no-terminal-period`.

    Never touches `two-denominator-solidus` (which factor moves under the
    exponent is a judgment call), `over-long`, `multi-assertion`, or
    anything in `sentence_lint` -- those stay advisory-only. Letter
    sub/superscripts (`K_d`, `E_g`, `2^N`) are left ASCII, per canon v2.
    `formula-ascii-subscript` (canon v3) is *never* applied here even
    though `lint_notation` detects it -- see the module docstring's
    "canon v3" paragraph for why a naive element+digits rewrite corrupts
    nomenclature (crown ethers, chain-length labels, ionic charges) too
    often to be mechanically safe.
    """
    if not sentence:
        return "", []

    applied: list[str] = []
    s = sentence

    s = _apply(
        s,
        _DIGIT_GROUPING_FULL_RE,
        lambda m: m.group(0).replace(",", ""),
        "digit-grouping",
        applied,
    )
    s = _apply(
        s,
        _TEX_SUBSCRIPT_SIMPLE_RE,
        lambda m: m.group(1).translate(_SUBSCRIPT_DIGIT_MAP),
        "tex-residue",
        applied,
    )
    s = _apply(
        s,
        _TEX_SUPERSCRIPT_SIMPLE_RE,
        lambda m: m.group(1).translate(_SUPERSCRIPT_DIGIT_MAP),
        "tex-residue",
        applied,
    )
    s = _apply(s, _ASCII_MULT_SUB_RE, r"\1×\2", "ascii-multiplication", applied)
    s = _apply(
        s,
        _E_NOTATION_RE,
        lambda m: f"{m.group(1)}×10{_format_superscript_exponent(m.group(2))}",
        "e-notation",
        applied,
    )
    s = _apply(
        s,
        _CARET_DIGIT_SUB_RE,
        lambda m: _format_superscript_exponent(m.group(1)),
        "caret-exponent",
        applied,
    )
    s = _apply(
        s,
        _ASCII_MINUS_EXP_RE,
        lambda m: m.group(1) + _format_superscript_exponent("-" + m.group(2)),
        "ascii-minus-exponent",
        applied,
    )
    s = _apply(s, _PLUSMINUS_RE, r"\1±\2", "ascii-plusminus", applied)

    micro_applied: list[str] = []
    s = _apply(
        s,
        _UG_UNIT_SUB_RE,
        lambda m: m.group(0).replace("ug", "µg"),
        "ascii-micro",
        micro_applied,
    )
    s = _apply(s, _MICRO_PREFIX_RE, _sub_micro_prefix, "ascii-micro", micro_applied)
    if micro_applied:
        applied.append("ascii-micro")

    s = _apply(s, _DEGREES_C_RE, lambda m: _num_unit(m, "°C"), "ascii-degrees", applied)
    s = _apply(
        s,
        _OHM_RE,
        lambda m: f"{m.group(1)}Ω",
        "ascii-ohm",
        applied,
    )
    s = _apply(s, _ANGSTROM_RE, "Å", "ascii-angstrom", applied)

    micrometre_applied: list[str] = []
    s = _apply(
        s,
        _MICROMETRE_WORD_RE,
        lambda m: _num_unit(m, "µm"),
        "ascii-micrometre",
        micrometre_applied,
    )
    s = _apply(
        s,
        _UM_UNIT_SUB_RE,
        lambda m: m.group(0).replace("um", "µm"),
        "ascii-micrometre",
        micrometre_applied,
    )
    if micrometre_applied:
        applied.append("ascii-micrometre")

    s = _apply(
        s,
        _HYPHEN_NUMERIC_RANGE_RE,
        lambda m: f"{m.group(1)}–{m.group(2)}",
        "hyphen-numeric-range",
        applied,
    )
    s = _apply(
        s,
        _ASCII_X_MULT_RE,
        lambda m: f"{m.group(1)}×",
        "ascii-x-multiplier",
        applied,
    )
    s = _apply(
        s,
        _RANGE_UNIT_REPEATED_RE,
        lambda m: f"{m.group('num1')}–{m.group('num2')} {m.group('unit')}",
        "range-unit-repeated",
        applied,
    )

    stripped = s.rstrip()
    if stripped and stripped[-1] not in ".?!:":
        s = stripped + "."
        applied.append("no-terminal-period")

    return s, applied


# ── authored-prose lint: memory titles and bodies ───────────────────────────
#
# Memory text follows the same canon as a claim sentence (Reto ruling
# 2026-11-13), but a memory body is mixed prose: it quotes sources, embeds
# code and shell, and sometimes carries a derivation that only works as
# math. :func:`mask_unauthored` blanks the spans the canon never touches so
# :func:`lint_authored_notation` runs `lint_notation` over what the author
# actually wrote. Detector-only: nothing here rewrites text or blocks a write.

_FENCE_RE = re.compile(r"^[ \t]*(```|~~~).*?^[ \t]*\1[ \t]*$", re.M | re.S)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_DISPLAY_MATH_RE = re.compile(r"\$\$.*?\$\$", re.S)
_MULTILINE_MATH_RE = re.compile(r"\$(?=[^$\n]*\n)[^$]*?\$", re.S)
_BLOCKQUOTE_RE = re.compile(r"^[ \t]*>.*$", re.M)
# A DOI at the start of a dash-delimited entry, or after the publication
# year in a list item, masks the whole entry line, including all text
# after the dash. A DOI mention in prose does not mark a citation entry.
_DOI = r"(?:(?:https?://(?:dx\.)?doi\.org/|doi:[ \t]*))?10\.\d{4,9}/[^\s`]+"
_LIST_MARKER = r"(?:[-+*]|\d+[.)])[ \t]+"
_DOI_ENTRY_RE = re.compile(
    rf"^[ \t]*(?:{_LIST_MARKER})?(?:`{_DOI}`|{_DOI})[ \t]+[—–][ \t]+[^\r\n]+"
    rf"|^[ \t]*{_LIST_MARKER}[^\r\n]+\b\d{{4}}\)?[ \t]+\({_DOI}\)[ \t]*(?=\r?$)",
    re.M | re.I,
)
# Quotes remain verbatim when source prose wraps across lines. Require a
# closing delimiter so an unfinished quotation cannot hide the remaining text.
_QUOTED_RE = re.compile(r'"[^"]*"|“[^”]*”')
_URL_RE = re.compile(r"https?://\S+")
#: ISO dates and file/module paths are names, not quantities: ``2026-08-22``
#: is no numeric range and ``src/precis/foo.py`` no two-denominator unit.
_CURRENCY_RE = re.compile(r"\$\d[\d.,]*[kKM]?\b")
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}(?:-\d{2})?\b")
_PATH_RE = re.compile(r"[\w.~-]*(?:/[\w.~:@-]*[A-Za-z_.][\w.~:@-]*)+(?:::\w+)*")
_FOUND_SUBSTRING_RE = re.compile(r"^[a-z-]+: '(.+?)' found")
#: Codes `lint_authored_notation` never reports. `formula-ascii-subscript` is
#: detector-only (~23% of matches are nomenclature) and NFKD already folds
#: `C60` to `C₆₀`, so it must not tag a memory (Reto 2026-11-13).
_AUTHORED_SKIP_CODES = frozenset({"formula-ascii-subscript"})


def _blank(m: re.Match[str]) -> str:
    """Same-length blank keeping newlines, so line numbers survive."""
    return re.sub(r"[^\n]", " ", m.group(0))


def mask_unauthored(text: str) -> str:
    """Blank quotes, DOI entries, code, display and multi-line math, and URLs.

    A single-line ``$…$`` is *not* masked: canon wants ``sp²``, not
    ``$sp^2$``. Only a derivation that spans lines, or a ``$$…$$`` block,
    may stay TeX.
    """
    for pattern in (
        _FENCE_RE,
        _DOI_ENTRY_RE,
        _INLINE_CODE_RE,
        _DISPLAY_MATH_RE,
        _MULTILINE_MATH_RE,
        _BLOCKQUOTE_RE,
        _QUOTED_RE,
        _URL_RE,
        _CURRENCY_RE,
        _ISO_DATE_RE,
        _PATH_RE,
    ):
        text = pattern.sub(_blank, text)
    return text


def _authored_finding_spans(
    text: str,
) -> list[tuple[str, str | None, int, int, str]]:
    """Shared core of the two authored-prose lints: ``(code, token, start,
    end, message)`` per finding, one per (code, token).

    Runs :func:`lint_notation` line by line over :func:`mask_unauthored`
    text. ``start``/``end`` index the flagged token in the ORIGINAL ``text``:
    masking is same-length (newlines preserved), so masked-line offsets map
    onto it 1:1. A finding without a token keeps span ``(0, 0)``.
    """
    out: list[tuple[str, str | None, int, int, str]] = []
    seen: set[tuple[str, str | None]] = set()
    offset = 0
    for raw in mask_unauthored(text or "").splitlines(keepends=True):
        line = raw.rstrip("\r\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")
        line_offset = offset
        offset += len(raw)
        if not line.strip():
            continue
        for message in lint_notation(line):
            code = message.split(":", 1)[0]
            if code in _AUTHORED_SKIP_CODES:
                continue
            token: str | None = None
            start = end = 0
            m = _FOUND_SUBSTRING_RE.match(message)
            needle = m.group(1) if m else None
            if code == "tex-residue":
                needle = next((c for c in ("$", "\\") if c in line), None)
            if code == "approx-spacing" and (approx := _check_approx_spacing(line)):
                lo, hi, _ = approx
                start, end = line_offset + lo, line_offset + hi
                token = line[lo:hi]
            elif needle and " " in needle and needle in line:
                token = needle.strip()
                at = line.index(needle)
                start = line_offset + at + (len(needle) - len(needle.lstrip()))
                end = start + len(token)
            elif needle:
                # Short needles ('x', '^') recur in the line; take the first
                # whitespace-delimited token that still trips this code.
                chosen: tuple[str, int] | None = None
                for at in (i for i in range(len(line)) if line.startswith(needle, i)):
                    lo = line.rfind(" ", 0, at) + 1
                    hi = line.find(" ", at + len(needle))
                    raw_tok = line[lo : hi if hi != -1 else len(line)]
                    cand = raw_tok.strip(".,;:()")
                    lead = len(raw_tok) - len(raw_tok.lstrip(".,;:()"))
                    if chosen is None or not chosen[0]:
                        chosen = (cand, lo + lead)  # fallback: first occurrence
                    if any(w.startswith(code + ":") for w in lint_notation(cand)):
                        chosen = (cand, lo + lead)
                        break
                if chosen is not None and chosen[0]:
                    token, rel = chosen
                    start = line_offset + rel
                    end = start + len(token)
            if (code, token) in seen:
                continue
            seen.add((code, token))
            out.append((code, token, start, end, message))
    return out


def lint_authored_notation(text: str) -> list[tuple[str, str | None, str]]:
    """``(code, offending token, canon message)`` for authored prose.

    Runs :func:`lint_notation` line by line over :func:`mask_unauthored`
    text so each finding can name the token that caused it; one finding
    per (code, token). `formula-ascii-subscript` is never reported (see
    ``_AUTHORED_SKIP_CODES``). Advisory only; ``[]`` for empty or clean input.
    """
    return [
        (code, token, message)
        for code, token, _start, _end, message in _authored_finding_spans(text)
    ]


def lint_authored_notation_spans(
    text: str,
) -> list[tuple[str, str | None, int, int]]:
    """``(code, token, start, end)`` for authored prose, offsets into ``text``.

    Same skips, dedup and token rules as :func:`lint_authored_notation`;
    ``start``/``end`` index the flagged token in the original text (the
    masking pass preserves length). A ``None`` token carries span ``(0, 0)``.
    Advisory only; ``[]`` for empty or clean input.
    """
    return [
        (code, token, start, end)
        for code, token, start, end, _message in _authored_finding_spans(text)
    ]
