"""Advisory notation lint (`src/precis/taproot/notation.py`) + its two wire-in
points (`taproot/authoring.py::seed_claim_hub`,
`taproot/hub.py::refine_claim_sentence`).

Pure-function unit tests for `lint_notation` and `normalize_notation`,
including the canon v2 ASCII->UTF-8 fallback table and the tilde/caret
carve-out fixes (`docs/backlog/nanopub-corpus-remediation.md` Phase 0/1);
the wire-in tests are DB-backed (real `refs`/`chunks` via the `store`
fixture), mirroring the setup style of `tests/test_taproot_hub.py` /
`tests/test_taproot_authoring.py`.
"""

from __future__ import annotations

from typing import Any

import pytest

from precis.taproot.authoring import seed_claim_hub
from precis.taproot.canon import CanonicalClaim
from precis.taproot.hub import mint_hub, refine_claim_sentence
from precis.taproot.notation import lint_notation, normalize_notation
from tests.workers._helpers import seed_ref

_CLEAN_SENTENCE = (
    "Hexagonal boron nitride encapsulation raises graphene mobility above "
    "10⁵ cm² V⁻¹ s⁻¹ at 300 K."
)


# ── never raises ────────────────────────────────────────────────────────


def test_lint_notation_empty_string_returns_empty_list() -> None:
    assert lint_notation("") == []


def test_lint_notation_never_raises_on_odd_input() -> None:
    # Advisory-only contract: no exception for any string input, including
    # ones that could confuse a naive regex (unmatched braces, stray
    # unicode, control chars).
    for s in ["\x00", "}{[", "\\" * 50, "^" * 50, "/" * 20, "a" * 5000]:
        assert isinstance(lint_notation(s), list)


# ── each pattern fires, named specifically ─────────────────────────────


def test_caret_exponent_fires() -> None:
    warnings = lint_notation("Mobility reaches 10^5 cm^2 V^-1 s^-1.")
    assert any("caret-exponent" in w for w in warnings)


def test_tex_residue_fires_on_dollar() -> None:
    warnings = lint_notation("Binding to C$_{60}$ is observed.")
    assert any("tex-residue" in w for w in warnings)


def test_tex_residue_fires_on_backslash() -> None:
    warnings = lint_notation("The moment is $\\mu_B$ per atom.")
    assert any("tex-residue" in w for w in warnings)


def test_digit_grouping_fires() -> None:
    warnings = lint_notation("The defect density reaches 4,600 per cm2.")
    assert any("digit-grouping" in w for w in warnings)


def test_ascii_multiplication_fires() -> None:
    warnings = lint_notation("Conductivity was 4.6 x 10 S per cm.")
    assert any("ascii-multiplication" in w for w in warnings)


def test_tilde_approximation_fires() -> None:
    warnings = lint_notation("Opening angles were observed near ~19 degrees.")
    assert any("tilde-approximation" in w for w in warnings)


def test_ascii_minus_exponent_fires() -> None:
    warnings = lint_notation("Mobility is quoted in cm2 V-1 s-1.")
    assert any("ascii-minus-exponent" in w for w in warnings)


def test_two_denominator_solidus_fires_on_cm2_per_vs() -> None:
    warnings = lint_notation("Mobility reaches 10 cm²/Vs at 300 K.")
    assert any("two-denominator-solidus" in w for w in warnings)


# ── canon v2: ASCII -> UTF-8 symbol respellings ─────────────────────────


def test_ascii_plusminus_fires_on_slash_form() -> None:
    warnings = lint_notation("The gap is 25 +/- 2 K.")
    assert any("ascii-plusminus" in w for w in warnings)


def test_ascii_plusminus_fires_on_bare_form() -> None:
    warnings = lint_notation("The gap is 25 +- 2 K.")
    assert any("ascii-plusminus" in w for w in warnings)


def test_ascii_micro_fires_on_ug_after_number() -> None:
    warnings = lint_notation("A dose of 50 ug was applied.")
    assert any("ascii-micro" in w for w in warnings)


def test_ascii_micro_fires_on_ug_slash_unit() -> None:
    warnings = lint_notation("The IC50 was reported in ug/mL.")
    assert any("ascii-micro" in w for w in warnings)


def test_ascii_micro_fires_on_micro_prefix_word() -> None:
    warnings = lint_notation("The complex binds at 5 micromolar concentration.")
    assert any("ascii-micro" in w for w in warnings)


# ── the unit-NAME vs unit-SYMBOL guard (`_NUMERAL_LEFT`) ────────────────
# SI writes a symbol with a numerical value and the name in words. Every
# rule below fired on adjectival prose before 2026-08-20; each case is a
# real corpus sentence that a rewrite would have damaged.


@pytest.mark.parametrize(
    "sentence,code",
    [
        # no value for the symbol to qualify -- the name is correct here
        ("The complex binds at micromolar concentration.", "ascii-micro"),
        ("Microsecond quantum coherence times have been demonstrated.", "ascii-micro"),
        ("Switching speeds of about a microsecond were reached.", "ascii-micro"),
        ("Bayesian force fields enable micron-scale catalysis.", "ascii-micrometre"),
        (
            "Assembled into cell-scale (micrometre-dimension) containers.",
            "ascii-micrometre",
        ),
        # a spelled-out numeral is still not a numerical value
        (
            "Ballistic transport over ten micrometres at room temperature.",
            "ascii-micrometre",
        ),
    ],
)
def test_unit_name_without_a_numeral_is_left_spelled_out(
    sentence: str, code: str
) -> None:
    assert not any(code in w for w in lint_notation(sentence))
    out, applied = normalize_notation(sentence)
    assert code not in applied
    assert out == sentence


def test_ascii_plusminus_does_not_eat_an_oxidation_state() -> None:
    """`Zn2+-sensing` -> `Zn2±sensing` destroys the charge and yields a
    meaningless string. Tolerance needs a numeral on BOTH sides; here the
    right-hand side is a hyphenated compound adjective."""
    for sentence in (
        "A BODIPY Zn2+-sensing gate was coupled via inner-filter transfer.",
        "RFdiffusion designed square-planar Ni2+-binding histidine sites.",
    ):
        assert not any("ascii-plusminus" in w for w in lint_notation(sentence))
        out, applied = normalize_notation(sentence)
        assert "ascii-plusminus" not in applied
        assert out == sentence


def test_ascii_degrees_converts_every_occurrence_including_the_singular() -> None:
    """A rule that rewrites some occurrences of a unit must rewrite all of
    them -- `deg(?:rees)?` matched only the plural, so this sentence came
    out carrying two spellings of one unit."""
    out, applied = normalize_notation(
        "Optimised thermal ramps (80 to 60 degrees C at 1 degree C/min) fold it."
    )
    assert applied == ["ascii-degrees"]
    assert out == "Optimised thermal ramps (80 to 60 °C at 1 °C/min) fold it."


def test_ascii_micro_does_not_fire_inside_ordinary_word() -> None:
    warnings = lint_notation("A software bug was fixed before the plugin shipped.")
    assert not any("ascii-micro" in w for w in warnings)


def test_ascii_degrees_fires_on_degrees_c() -> None:
    warnings = lint_notation("Annealing was carried out at 25 degrees C.")
    assert any("ascii-degrees" in w for w in warnings)


def test_ascii_degrees_fires_on_deg_c() -> None:
    warnings = lint_notation("Annealing was carried out at 25 deg C.")
    assert any("ascii-degrees" in w for w in warnings)


def test_ascii_degrees_fires_on_degc() -> None:
    warnings = lint_notation("Annealing was carried out at 25 degC.")
    assert any("ascii-degrees" in w for w in warnings)


def test_ascii_ohm_fires_on_bare_ohm() -> None:
    warnings = lint_notation("Sheet resistance is 50 Ohm per square.")
    assert any("ascii-ohm" in w for w in warnings)


def test_ascii_ohm_fires_on_kohm() -> None:
    warnings = lint_notation("Sheet resistance is 50 kOhm per square.")
    assert any("ascii-ohm" in w for w in warnings)


def test_ascii_ohm_fires_on_mohm() -> None:
    warnings = lint_notation("Contact resistance is 2 MOhm.")
    assert any("ascii-ohm" in w for w in warnings)


def test_ascii_angstrom_fires_on_spelled_out_angstrom() -> None:
    warnings = lint_notation("The bond length is 1.5 Angstrom.")
    assert any("ascii-angstrom" in w for w in warnings)


def test_ascii_angstrom_fires_case_insensitively() -> None:
    warnings = lint_notation("The bond length is 1.5 angstrom.")
    assert any("ascii-angstrom" in w for w in warnings)


def test_ascii_micrometre_fires_on_micrometer() -> None:
    warnings = lint_notation("The film is 500 micrometer thick.")
    assert any("ascii-micrometre" in w for w in warnings)


def test_ascii_micrometre_fires_on_micron() -> None:
    warnings = lint_notation("The film is 500 micron thick.")
    assert any("ascii-micrometre" in w for w in warnings)


def test_ascii_micrometre_fires_on_um_as_unit() -> None:
    warnings = lint_notation("The film is 500 um thick.")
    assert any("ascii-micrometre" in w for w in warnings)


def test_ascii_micrometre_does_not_fire_inside_ordinary_word() -> None:
    warnings = lint_notation("The forum discussed aluminum and vacuum chamber design.")
    assert not any("ascii-micrometre" in w for w in warnings)


def test_e_notation_fires_on_lowercase_e() -> None:
    warnings = lint_notation("The defect density reaches 4.6e-6 per cm2.")
    assert any("e-notation" in w for w in warnings)


def test_e_notation_fires_on_uppercase_e() -> None:
    warnings = lint_notation("The defect density reaches 4.6E-6 per cm2.")
    assert any("e-notation" in w for w in warnings)


def test_e_notation_fires_on_positive_exponent() -> None:
    warnings = lint_notation("The count reaches 1e3 events.")
    assert any("e-notation" in w for w in warnings)


def test_e_notation_does_not_fire_on_hex_revision_hash() -> None:
    # gr674576: precis prints 'skill rev <sha8>' on every whole-skill
    # serve and agents cite it back; a <digits>e<digits> sha shape is an
    # identifier, not a quantity. Same floor as git's short sha (7+).
    for sentence in [
        "read from precis-relations (rev 6e521678).",
        "The fix landed in 1234e567 and was verified.",
        "See commit 12345e67 for the guard.",
        "See commit 123456e7 for the guard.",
        "Abbreviated 123e456 still identifies the commit.",
        "The run continued through 1234567e8 without a gap.",
    ]:
        warnings = lint_notation(sentence)
        assert not any("e-notation" in w for w in warnings), (sentence, warnings)


def test_e_notation_still_fires_below_the_hash_floor() -> None:
    # Six chars is neither a git abbreviation nor a sane
    # mantissa+exponent, so a bare '123e45' keeps warning.
    warnings = lint_notation("An extrapolated value near 123e45 was used.")
    assert any("e-notation" in w for w in warnings)


def test_e_notation_fires_on_signed_exponent_past_hex_run() -> None:
    # review td674955: the exemption covers a *complete* hex token only --
    # a '.', '+' or '-' followed by a digit is a fraction or a signed
    # exponent, never part of a hash, so '123456e-6' still warns.
    for sentence in [
        "The count was 123456e-6 in the sample.",
        "The count was 123456e+6 in the sample.",
        "The count was 1234567e-6 in the sample.",
        "The count was 1234567.6e-6 in the sample.",
    ]:
        warnings = lint_notation(sentence)
        assert any("e-notation" in w for w in warnings), (sentence, warnings)


def test_normalize_notation_rewrites_signed_exponent_past_hex_run() -> None:
    # Same guard on the rewriter side: a signed exponent after a 7+-char
    # hex run normalizes to '×10' superscript form, it is not left alone
    # as a hash would be.
    out, codes = normalize_notation("The count was 123456e-6 in the sample.")
    assert out == "The count was 123456×10⁻⁶ in the sample."
    assert codes == ["e-notation"]
    out, codes = normalize_notation("The count was 123456e+6 in the sample.")
    assert out == "The count was 123456×10⁶ in the sample."
    assert codes == ["e-notation"]


def test_normalize_notation_leaves_hex_revision_hash_alone() -> None:
    # The shared regex guards the rewriter too (gr674576): unguarded,
    # 'rev 6e521678' normalized to 'rev 6×10⁵²¹⁶⁷⁸'.
    sentence = "The behaviour changed in 6e521678 and persists."
    out, codes = normalize_notation(sentence)
    assert out == sentence
    assert codes == []


# ── canon v3: hyphen-numeric-range, ascii-x-multiplier ──────────────────


def test_hyphen_numeric_range_fires() -> None:
    warnings = lint_notation("The resin gold capacity was 300-800 mg/g.")
    assert any("hyphen-numeric-range" in w for w in warnings)


def test_hyphen_numeric_range_fires_on_ratio_before_x() -> None:
    # '10-100x' -- a ratio range; the en dash is still correct here even
    # though a separate rule ('ascii-x-multiplier') also fires on the 'x'.
    warnings = lint_notation("Switches show a 10-100x stiffness ratio.")
    assert any("hyphen-numeric-range" in w for w in warnings)


def test_hyphen_numeric_range_does_not_fire_on_nomenclature() -> None:
    for sentence in _NOMENCLATURE_HYPHEN_SENTENCES:
        warnings = lint_notation(sentence)
        assert not any("hyphen-numeric-range" in w for w in warnings), (
            sentence,
            warnings,
        )


def test_hyphen_numeric_range_does_not_fire_on_named_method() -> None:
    # 'M06-2X' -- a DFT functional name, not a numeric range.
    warnings = lint_notation("Energies were computed at SMD/M06-2X level.")
    assert not any("hyphen-numeric-range" in w for w in warnings)


@pytest.mark.parametrize(
    "identifier",
    ["qwen3.6-27b-q8_0", "package3.16-27b", "model_6-27b", "模型6-27b"],
)
def test_hyphen_numeric_range_preserves_identifiers(identifier: str) -> None:
    sentence = f"The selected model is {identifier}."
    assert not any("hyphen-numeric-range" in w for w in lint_notation(sentence))
    out, codes = normalize_notation(sentence)
    assert out == sentence
    assert "hyphen-numeric-range" not in codes


@pytest.mark.parametrize("numeric_range", ["0.7-0.9 mg", "6-27 mg", "16-27b"])
def test_hyphen_numeric_range_preserves_standalone_detection(
    numeric_range: str,
) -> None:
    sentence = f"The measured range is {numeric_range}."
    assert any("hyphen-numeric-range" in w for w in lint_notation(sentence))
    out, codes = normalize_notation(sentence)
    assert out == sentence.replace("-", "–")
    assert "hyphen-numeric-range" in codes


# Pople basis sets are nomenclature hyphens, not ranges. Found on
# fi191307, which no reword could clear: keeping the basis set kept the
# lint, dropping it failed numeric-token preservation
# (docs/backlog/hyphen-numeric-range-fires-on-pople-basis-sets.md).
_POPLE_BASIS_SENTENCES: list[str] = [
    "DFT calculations at the B3LYP/6-311G(d,p) level identify fused nanobuds.",
    "Geometries were optimized with HF/3-21G before refinement.",
    "Single-point energies used MP2/6-31G* on the relaxed structures.",
    "The 4-31G basis reproduces the measured barrier within 0.1 eV.",
    "Frequencies were computed at 6-31G** and scaled by 0.96.",
]


@pytest.mark.parametrize("sentence", _POPLE_BASIS_SENTENCES)
def test_hyphen_numeric_range_does_not_fire_on_pople_basis(
    sentence: str,
) -> None:
    warnings = lint_notation(sentence)
    assert not any("hyphen-numeric-range" in w for w in warnings), warnings


@pytest.mark.parametrize("sentence", _POPLE_BASIS_SENTENCES)
def test_pople_basis_survives_normalize_notation_unchanged(
    sentence: str,
) -> None:
    # normalize_notation shares the detector's regex, so an unguarded
    # match would rewrite '6-311G' to '6\u2013311G' and corrupt the basis set.
    out, codes = normalize_notation(sentence)
    assert "hyphen-numeric-range" not in codes, codes
    assert "\u2013" not in out, out


def test_hyphen_numeric_range_still_fires_on_memory_size_range() -> None:
    # The Pople guard must not swallow a real range that happens to abut a
    # bare 'G'. '24-25G' of memory is the one such corpus hit (2026-08-31
    # dry run over 119,279 sentences), which is why the guard matches the
    # whole Pople shape rather than just the trailing 'G'.
    warnings = lint_notation("Wired memory flapped between 24-25G for 20 min.")
    assert any("hyphen-numeric-range" in w for w in warnings), warnings


def test_hyphen_numeric_range_still_fires_before_g_unit() -> None:
    warnings = lint_notation("The measured modulus spans 5-10 GPa.")
    assert any("hyphen-numeric-range" in w for w in warnings), warnings


def test_ascii_x_multiplier_fires() -> None:
    warnings = lint_notation("Antennae provide a 1.61x U/V selectivity gain.")
    assert any("ascii-x-multiplier" in w for w in warnings)


def test_ascii_x_multiplier_does_not_fire_on_grid_label() -> None:
    # '2x2' -- a grid/supercell label, not a multiplier; the 'x' is
    # followed by another digit, so no word boundary sits after it.
    warnings = lint_notation("A 2x2 supercell was used for the calculation.")
    assert not any("ascii-x-multiplier" in w for w in warnings)


def test_ascii_x_multiplier_does_not_fire_on_handle_range() -> None:
    # 'pa4249x' is a ref-handle range (pa42490 to pa42499), not a number
    # times something: the digit run is glued to the handle prefix, so no
    # word boundary sits before it (gr694538). The normalize path must not
    # rewrite it either.
    sentence = "The pa4249x range has 5 merged pairs."
    warnings = lint_notation(sentence)
    assert not any("ascii-x-multiplier" in w for w in warnings)
    out, codes = normalize_notation(sentence)
    assert "×" not in out, out
    assert "ascii-x-multiplier" not in codes, codes


def test_ascii_x_multiplier_does_not_fire_on_standard_name() -> None:
    # 'LPDDR5x' is a memory-standard name (gr695731): the digit follows a
    # letter, so no word boundary sits before it.
    sentence = "273 GB/s of local LPDDR5x"
    assert not any("ascii-x-multiplier" in w for w in lint_notation(sentence))
    out, codes = normalize_notation(sentence)
    assert out.rstrip(".") == sentence, out
    assert "ascii-x-multiplier" not in codes, codes


def test_ascii_x_multiplier_exempts_slice_and_board_labels() -> None:
    # 'Slice 1x' / 'the 2x board' name a slice or board, not a multiplier;
    # following the audit would rename it.
    for sentence in (
        "Slice 1x, the exec primitive for boards.",
        "See slice 1x for details.",
        "The 2x board fixture was reused.",
    ):
        assert not any("ascii-x-multiplier" in w for w in lint_notation(sentence))
        out, codes = normalize_notation(sentence)
        assert "×" not in out, out
        assert "ascii-x-multiplier" not in codes, codes
    # A real multiplier next to those words still fires.
    assert any("ascii-x-multiplier" in w for w in lint_notation("Slice rates rose 3x."))


# ── 2026-08-20 numeric-value policy: range-unit-repeated ─────────────────


def test_range_unit_repeated_fires_on_en_dash() -> None:
    warnings = lint_notation("The bulk modulus spans 9 GPa–12 GPa across samples.")
    assert any("range-unit-repeated" in w for w in warnings)


def test_range_unit_repeated_fires_on_ascii_hyphen() -> None:
    warnings = lint_notation("The bulk modulus spans 9 GPa-12 GPa across samples.")
    assert any("range-unit-repeated" in w for w in warnings)


def test_range_unit_repeated_does_not_fire_on_unit_stated_once() -> None:
    # The correctly-formed shape -- unit once, after the second endpoint.
    warnings = lint_notation("The bulk modulus spans 9–12 GPa across samples.")
    assert not any("range-unit-repeated" in w for w in warnings)


def test_range_unit_repeated_does_not_fire_on_genuine_unit_change() -> None:
    # Not a duplication -- the two endpoints carry different units.
    warnings = lint_notation("Pressure rose from 9 GPa-12 kPa during the ramp.")
    assert not any("range-unit-repeated" in w for w in warnings)


def test_range_unit_repeated_does_not_fire_on_named_method() -> None:
    warnings = lint_notation("Energies were computed at SMD/M06-2X level.")
    assert not any("range-unit-repeated" in w for w in warnings)


def test_range_unit_repeated_does_not_fire_on_nomenclature() -> None:
    for sentence in _NOMENCLATURE_HYPHEN_SENTENCES:
        warnings = lint_notation(sentence)
        assert not any("range-unit-repeated" in w for w in warnings), (
            sentence,
            warnings,
        )


@pytest.mark.parametrize("identifier", ["model_4b-4b", "model.4b-4b", "模型4b-4b"])
def test_range_unit_repeated_does_not_fire_on_identifier(identifier: str) -> None:
    # Same `(?<![-\w.])` guard as hyphen-numeric-range: `4b-4b` here is a
    # model/package version tag, not a duplicated unit (gr695785) -- and
    # normalize must leave the identifier byte-identical.
    sentence = f"Runs used {identifier} throughout."
    assert not any("range-unit-repeated" in w for w in lint_notation(sentence))
    out, codes = normalize_notation(sentence)
    assert identifier in out
    assert "range-unit-repeated" not in codes


def test_range_unit_repeated_does_not_fire_on_orbital_label() -> None:
    # `4s-4s` names one orbital interaction twice (gr720667): the digit and
    # letter are a single orbital label, `s` is never seconds, and the
    # suggested rewrite (`4 s-4 s` -> `4-4 s`) would corrupt the chemistry.
    # Both dash spellings, every orbital letter, and superscript occupancy.
    for label in ("4s-4s", "4s–4s", "2p–2p", "3d-3d", "5f–5f", "4s²–4s²"):
        sentence = f"The Cu-Cu {label} orbital interaction defines the bond."
        assert not any("range-unit-repeated" in w for w in lint_notation(sentence)), (
            label
        )
        out, codes = normalize_notation(sentence)
        assert label in out
        assert "range-unit-repeated" not in codes


@pytest.mark.parametrize("span", ["1930s-1950s", "1930s–1950s", "1890s – 1910s"])
def test_range_unit_repeated_preserves_decade_span(span: str) -> None:
    sentence = f"The paper surveys {span} switching theory."
    assert lint_notation(sentence) == []
    assert normalize_notation(sentence) == (sentence, [])


def test_range_unit_repeated_still_fires_on_seconds() -> None:
    # The orbital-label guard must not shield a real unit duplication:
    # canonically spaced seconds, and a multi-digit unspaced value (the
    # guard anchors to a single digit -- principal quantum numbers run 1-7),
    # and two different single-digit labels (`4s–5s`), not a verbatim repeat.
    for sentence in (
        "The pulse lasts 9 s-12 s in the control run.",
        "The pulse lasts 12s-15s in the control run.",
        "The pulse lasts 4s–5s in the control run.",
        "The run lasts 1930 s–1950 s in the control run.",
        "The run lasts 1931s–1950s in the control run.",
    ):
        assert any("range-unit-repeated" in w for w in lint_notation(sentence)), (
            sentence
        )


def test_range_unit_repeated_still_fires_on_orbital_like_units() -> None:
    # A unit that merely STARTS with an orbital letter is still a unit:
    # `fs`/`ps`/`ds` are femto-/pico-/deciseconds, `s⁻¹` a frequency, `dB`
    # decibels. Only a bare orbital letter plus optional superscript
    # occupancy is an orbital label (td732122 review of gr720667).
    for sentence in (
        "The pump pulse spans 4fs-5fs at the sample.",
        "The jitter budget is 2ps–3ps across channels.",
        "The gate holds 4ds–5ds before release.",
        "Rates rose from 4s⁻¹-9s⁻¹ during the ramp.",
        "Rates rose from 1930s⁻¹–1950s⁻¹ during the ramp.",
        "The sweep ran 4dB-5dB above threshold.",
    ):
        assert any("range-unit-repeated" in w for w in lint_notation(sentence)), (
            sentence
        )
    out, codes = normalize_notation("The pump pulse spans 4fs-5fs.")
    assert "range-unit-repeated" in codes
    assert "4–5 fs" in out


def test_range_unit_repeated_auto_fixes() -> None:
    out, codes = normalize_notation(
        "The bulk modulus spans 9 GPa-12 GPa across samples."
    )
    assert "range-unit-repeated" in codes
    assert "9–12 GPa" in out
    assert "GPa-12 GPa" not in out


# ── canon v3: formula-ascii-subscript (lint-only, never auto-rewritten) ──


def test_formula_ascii_subscript_fires_on_fullerene() -> None:
    warnings = lint_notation("The C60 fullerene was covalently attached.")
    assert any("formula-ascii-subscript" in w for w in warnings)


def test_formula_ascii_subscript_fires_on_multi_element_formula() -> None:
    warnings = lint_notation("Fe3O4 nanoparticles catalysed the reaction.")
    assert any("formula-ascii-subscript" in w for w in warnings)


def test_formula_ascii_subscript_does_not_fire_on_ionic_charge() -> None:
    # 'Mg2+' wants a superscript, not a subscript -- flagging it under
    # this code would misdirect a fix, so it's excluded outright.
    warnings = lint_notation("Selectivity for Mg2+ over Li+ was measured.")
    assert not any("formula-ascii-subscript" in w for w in warnings)


def test_formula_ascii_subscript_does_not_fire_on_nomenclature_hyphens() -> None:
    for sentence in _NOMENCLATURE_HYPHEN_SENTENCES:
        warnings = lint_notation(sentence)
        assert not any("formula-ascii-subscript" in w for w in warnings), (
            sentence,
            warnings,
        )


def test_normalize_notation_never_touches_formula_ascii_subscript() -> None:
    # Advisory-only: normalize_notation must never rewrite this class,
    # even though lint_notation detects it (corpus dry run found ~1/3 of
    # naive matches are nomenclature, not stoichiometry -- see module
    # docstring's "canon v3" paragraph).
    for sentence in [
        "The C60 fullerene was covalently attached.",
        "Fe3O4 nanoparticles catalysed the reaction.",
    ]:
        out, codes = normalize_notation(sentence)
        assert "formula-ascii-subscript" not in codes
        assert out.rstrip(".") == sentence.rstrip("."), (sentence, out)


# ── canon v2: tilde/caret carve-out fixes ───────────────────────────────


def test_tilde_proportionality_does_not_fire() -> None:
    # 'E_g ~ 1/W' -- proportionality between two expressions, not
    # approximation of a bare quantity.
    warnings = lint_notation("The band gap follows E_g ~ 1/W scaling.")
    assert not any("tilde-approximation" in w for w in warnings)


def test_tilde_approximation_still_fires_next_to_quantity() -> None:
    warnings = lint_notation("Opening angles were observed near ~19 degrees.")
    assert any("tilde-approximation" in w for w in warnings)


def test_tilde_section_selector_does_not_fire() -> None:
    # gr674776: '<slug>~N' / '<slug> ~N' is how get ids and skill outlines
    # name a numbered section -- not approximation. Same for handles and
    # 'kind:id' refs, with and without a space before the '~'. A bare
    # alphabetic word counts only when it is a real skill slug.
    for sentence in [
        "The outline lists precis-quest-help~14.",
        "The outline lists precis-quest-help ~14.",
        "The remember~14 section covers filing.",
        "See the remember ~14 section for filing.",
        "See the soul ~2 section for the index.",
        "See me674763~2 for the follow-up.",
        "See me674763 ~2 for the follow-up.",
        "See gr674776 ~1 for the audit trail.",
        "Cite paper:acheson26~12 for the table.",
        "Chunk ding25a~13 carries the table.",
        "Chunk ding25a ~13 carries the table.",
        "See (li24~5) for the table.",
        "See ep1234567b1~12 and us20260057250a1~3 for the claims.",
        "Cite paper:acheson26 ~12 for the table.",
        "Cite memory:6184~3 for the detail.",
    ]:
        warnings = lint_notation(sentence)
        assert not any("tilde-approximation" in w for w in warnings), sentence


def test_tilde_selector_exemption_does_not_hide_later_approximation() -> None:
    warnings = lint_notation("See precis-quest-help~14 for the ~19 nm result.")
    assert any("tilde-approximation" in w for w in warnings)


def test_tilde_after_plain_word_still_fires() -> None:
    # A bare letter or ordinary word left of '~' is no selector.
    warnings = lint_notation("The crystallite grows x ~5 mm per hour.")
    assert any("tilde-approximation" in w for w in warnings)


def test_tilde_after_punctuation_or_symbol_still_fires() -> None:
    # td675489 review: punctuation alone or a math symbol left of '~' is
    # no selector base -- these are genuine approximations and must warn.
    for sentence in [
        "The median crystallite size: ~19 nm across samples.",
        "Two regimes meet at - ~19 nm thickness.",
        "The gap opens at E_g ~5 eV.",
        "Opening angles were observed near ~19 degrees.",
        "Compare zhang-liu24~5 for this measurement.",
        "The ml22 ~5 samples are ready.",
        "The ai99 ~5 samples are ready.",
        "The ml22~ 5 samples are ready.",
    ]:
        warnings = lint_notation(sentence)
        assert any("tilde-approximation" in w for w in warnings), sentence


def test_tilde_selector_probe_covers_plugin_slugs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A plugin-contributed skill slug is only visible through the
    # registered probe -- the packaged-corpus fallback never sees it.
    from precis.taproot import notation

    monkeypatch.setattr(notation, "_SKILL_SLUG_PROBE", lambda slug: slug == "plugskill")
    warnings = lint_notation("See plugskill ~3 for the routing rules.")
    assert not any("tilde-approximation" in w for w in warnings)


def test_caret_letter_superscript_does_not_fire() -> None:
    # '2^N' -- a letter superscript; canon keeps these ASCII.
    warnings = lint_notation("Conductance scales as 2^N with system size.")
    assert not any("caret-exponent" in w for w in warnings)


def test_caret_digit_exponent_still_fires() -> None:
    warnings = lint_notation("Mobility reaches 10^5 cm^2 V^-1 s^-1.")
    assert any("caret-exponent" in w for w in warnings)


def test_letter_subscripts_never_warn() -> None:
    # K_d, E_g, ΔG_aq, R_Q -- Unicode has no subscript d/g; canon keeps
    # underscore form. No rule should push these toward Unicode.
    for sentence in [
        "K_d for the complex is 3 nM.",
        "E_g increases with strain.",
        "ΔG_aq favors the bound state.",
        "R_Q sets the resistance quantum.",
    ]:
        assert lint_notation(sentence) == [], sentence


def test_approx_spacing_relation_form_does_not_fire() -> None:
    # 'n ≈ 10²²' -- binary relation, symbol on the left, space on both
    # sides is correct.
    warnings = lint_notation("Carrier density n ≈ 10²² cm⁻³ is reported.")
    assert not any("approx-spacing" in w for w in warnings)


def test_approx_spacing_expression_lhs_keeps_spaces() -> None:
    ok = lint_notation("The ratio exp(8.12) ≈ 3400× holds.")
    assert not any("approx-spacing" in w for w in ok)
    bad = lint_notation("The ratio exp(8.12)≈3400× holds.")
    assert any("approx-spacing" in w for w in bad)


def test_approx_spacing_wrapped_expression_lhs_keeps_spaces() -> None:
    # Grouping parens, an assignment, and an inner space must not hide the
    # computed left operand (canon: 'exp(8.12) ≈ 3400×' in every wrapping).
    for sentence in [
        "(exp(8.12) ≈ 3400×)",
        "ΔE=exp(8.12) ≈ 3400× holds.",
        "The ratio exp(a + b) ≈ 3400× holds.",
        "The ratio exp( 8.12) ≈ 3400× holds.",
        "The ratio (exp(8.12)) ≈ 3400× holds.",
    ]:
        assert not any("approx-spacing" in w for w in lint_notation(sentence)), sentence


def test_approx_spacing_wrapped_expression_lhs_missing_space_fires() -> None:
    for sentence in ["(exp(8.12)≈3400×)", "ΔE=exp(8.12)≈3400× holds."]:
        assert any("approx-spacing" in w for w in lint_notation(sentence)), sentence


def test_approx_spacing_citation_bracket_quantity_does_not_fire() -> None:
    # '[12]≈1 Å' -- a citation is not a computed expression; no space is right.
    warnings = lint_notation("The gap was reported [12]≈1 Å at the interface.")
    assert not any("approx-spacing" in w for w in warnings)


def test_approx_spacing_relation_missing_space_fires() -> None:
    warnings = lint_notation("Carrier density n≈10²² cm⁻³ is reported.")
    assert any("approx-spacing" in w for w in warnings)


def test_approx_spacing_quantity_form_does_not_fire() -> None:
    # '≈1 Å' -- modifying a bare quantity, no space is correct.
    warnings = lint_notation("The gap is ≈1 Å at the interface.")
    assert not any("approx-spacing" in w for w in warnings)


def test_approx_spacing_quantity_extra_space_fires() -> None:
    warnings = lint_notation("The gap is ≈ 1 Å at the interface.")
    assert any("approx-spacing" in w for w in warnings)


@pytest.mark.parametrize("span", ["≈ 10¹²", "f₀≈10¹²", "f₀≈ 10¹²"])
def test_approx_spacing_anchors_the_offending_span(span: str) -> None:
    from precis.taproot.notation import lint_authored_notation_spans

    prefix = "Estimates\nThe rate is f₀ ≈ 10¹² s⁻¹ and a second estimate reads "
    text = f"{prefix}{span} in the report."
    assert lint_authored_notation_spans(text) == [
        ("approx-spacing", span, len(prefix), len(prefix) + len(span))
    ]
    assert any(f"{span!r} found" in warning for warning in lint_notation(text))


def test_approx_spacing_left_spaced_symbol_does_not_fire() -> None:
    # 'n ≈10' and '≈' ending a line: a space before '≈' with a symbol on
    # the left is already the relation form; the right side is tolerated.
    for sentence in [
        "Carrier density n ≈10²² cm⁻³ is reported.",
        "The binding energy E_b ≈",
        "The binding energy f₀ ≈",
    ]:
        assert not any("approx-spacing" in w for w in lint_notation(sentence)), sentence


def test_approx_spacing_line_wrapped_relation_does_not_fire() -> None:
    # A hard wrap leaves '≈' ending a line; the line-wise authored lint
    # must not flag it.
    from precis.taproot.notation import lint_authored_notation_spans

    text = "Estimates\nThe binding energy E_b ≈\n47 k_BT in the report."
    assert not any(
        code == "approx-spacing" for code, *_ in lint_authored_notation_spans(text)
    )


# ── negative cases — must NOT fire ──────────────────────────────────────


def test_single_denominator_solidus_units_do_not_fire() -> None:
    for sentence in [
        "Sheet conductance is reported in S/cm.",
        "Transconductance was measured as mA/µm.",
        "The tunneling spectrum dI/dV shows a gap.",
        "Subthreshold swing is 70 mV/dec.",
    ]:
        warnings = lint_notation(sentence)
        assert not any("two-denominator-solidus" in w for w in warnings), (
            sentence,
            warnings,
        )


@pytest.mark.parametrize(
    "basis", ["def2-TZVP", "def2-TZVPP", "def2-SVP", "def2-QZVPPD", "def2-SV(P)"]
)
def test_method_basis_label_does_not_fire_solidus(basis: str) -> None:
    """gr722410: the solidus separates a method from its basis set."""
    sentence = f"Energies were calculated with revPBE-D3(BJ)/{basis}."
    assert lint_notation(sentence) == []
    assert any(
        "two-denominator-solidus" in warning
        for warning in lint_notation(sentence + " Mobility is 10 cm²/Vs.")
    )


@pytest.mark.parametrize(
    "denominator", ["def", "def2-TZVPextra", "def2-TZVP-extra", "Vs", "sprocket"]
)
def test_basis_exemption_does_not_hide_other_denominators(denominator: str) -> None:
    assert any(
        "two-denominator-solidus" in warning
        for warning in lint_notation(f"The rate is 5 widgets/{denominator}.")
    )


def test_chemical_formula_and_miller_surface_do_not_fire_solidus() -> None:
    """gr530995: `PdH/Pd(111)` names a hydride over a Miller-index facet --
    chemistry, not a compound unit. The lint must still fire on a real
    two-denominator unit and on a non-formula letter run."""
    for sentence in [
        "XAS on PdH/Pd(111) shows the hydride phase.",
        "HER activity is reported for MoS2/Pt(111).",
        "Oxidation proceeds on Fe3O4/Au(110).",
    ]:
        warnings = lint_notation(sentence)
        assert not any("two-denominator-solidus" in w for w in warnings), (
            sentence,
            warnings,
        )
    # the real ambiguity still fires...
    assert any(
        "two-denominator-solidus" in w
        for w in lint_notation("Mobility reaches 10 cm²/Vs at 300 K.")
    )
    # ...and a letter run that is no unit and no formula still fires
    assert any(
        "two-denominator-solidus" in w
        for w in lint_notation("The rate reaches 5 widgets/sprocket.")
    )


def test_named_method_pair_do_not_fire_solidus() -> None:
    """gr722272: `CBMC/CFCMC` names two Monte Carlo methods as printed --
    an all-caps acronym on both sides of the slash is a name pair, not a
    compound-unit denominator. Real two-denominator units and a
    non-acronym left token still fire."""
    for sentence in [
        "Adsorption free energies were computed by CBMC/CFCMC.",
        "The DFT/MD scheme couples a static surface to dynamics.",
    ]:
        warnings = lint_notation(sentence)
        assert not any("two-denominator-solidus" in w for w in warnings), (
            sentence,
            warnings,
        )
    assert any(
        "two-denominator-solidus" in w
        for w in lint_notation("Mobility reaches 10 cm²/Vs at 300 K.")
    )
    assert any(
        "two-denominator-solidus" in w
        for w in lint_notation("The rate reaches 5 widgets/sprocket.")
    )


def test_nomenclature_hyphens_do_not_fire_ascii_minus_exponent() -> None:
    warnings = lint_notation(
        "The 5-8-5 defect pair is observed in the graphene lattice."
    )
    assert not any("ascii-minus-exponent" in w for w in warnings)


# `ascii-minus-exponent` false-positive corpus audit
# (docs/backlog/nanopub-corpus-remediation.md): a naive "letter immediately
# before a hyphen-digit" pattern fired on chemical/material nomenclature
# 146-of-149 times corpus-wide. The rule now fires only when a *standalone*
# accepted unit symbol (`_ACCEPTED_DENOMINATORS`) immediately precedes the
# hyphen -- so `ZSM-5` never matches even though `M` alone is an accepted
# unit, because the token there is `ZSM`, not `M`.
_NOMENCLATURE_HYPHEN_SENTENCES: list[str] = [
    "Fe-ZSM-5 selectively catalyzes the reaction.",
    "MOF-74 exhibits open metal sites for gas capture.",
    "UiO-66 shows exceptional thermal stability.",
    "MIL-101(Fe) was synthesized under solvothermal conditions.",
    "PCN-222-MBA displayed enhanced catalytic turnover.",
    "TJU-21 was characterized by powder XRD.",
    "HKUST-1 exhibits a Langmuir surface area above 2000 m2 per gram.",
    "VOTCPP-PIF-1 was deployed as a chemiresistive sensor.",
    "Features below sub-10-nm scale were resolved by TEM.",
    "The climate orchestrator's cycle-0 count is recorded.",
    "E. coli K-12 was cultured overnight.",
    "The K-12 strain was cultured overnight.",
    "The cycle-00 label is preserved.",
    # gr695731: an article directly before the token marks a name (an
    # eval-set id, a ribbon label), not a unit written after a value.
    "the km-8 taxonomy set, llm_eval compare harness",
    "The ruling skips the km-8 quality gate.",
    "Scored on a km-8 rerun.",
    "An N-6-ZGNR edge binds the adatom.",
]


def test_nomenclature_hyphens_never_fire_ascii_minus_exponent_lint() -> None:
    for sentence in _NOMENCLATURE_HYPHEN_SENTENCES:
        warnings = lint_notation(sentence)
        assert not any("ascii-minus-exponent" in w for w in warnings), (
            sentence,
            warnings,
        )


def test_nomenclature_hyphens_survive_normalize_notation_unchanged() -> None:
    for sentence in _NOMENCLATURE_HYPHEN_SENTENCES:
        out, codes = normalize_notation(sentence)
        assert "ascii-minus-exponent" not in codes, (sentence, codes)
        # No rule in this table should touch the sentence at all -- compare
        # ignoring only the unrelated no-terminal-period fix.
        assert out.rstrip(".") == sentence.rstrip("."), (sentence, out)


def test_real_unit_minus_exponents_still_fire_and_convert() -> None:
    # The discriminator: a standalone accepted unit symbol (not a
    # multi-letter compound-name token) immediately left of the hyphen.
    cases = [
        ("Mobility was 500 cm2 V-1 s-1.", "V⁻¹ s⁻¹"),
        ("The rate constant is 4.2 M-1 s-1.", "M⁻¹ s⁻¹"),
        ("Sheet resistance falls off as cm-2.", "cm⁻²"),
        ("Sensitivity is 2 K-1.", "K⁻¹"),
        ("The decay rate is 2 cycle-1.", "cycle⁻¹"),
        # `A` is the ampere here, not the article (gr695731).
        ("The cell ran at 2 A cm-2.", "A cm⁻²"),
    ]
    for sentence, expected_fragment in cases:
        warnings = lint_notation(sentence)
        assert any("ascii-minus-exponent" in w for w in warnings), sentence
        out, codes = normalize_notation(sentence)
        assert "ascii-minus-exponent" in codes, (sentence, codes)
        assert expected_fragment in out, (sentence, out)


def test_explicit_kelvin_minus_exponent_is_not_a_strain_name() -> None:
    sentence = "The coefficient has units K^-12."
    assert any("ascii-minus-exponent" in w for w in lint_notation(sentence))
    out, codes = normalize_notation(sentence)
    assert out == "The coefficient has units K⁻¹²."
    # Caret normalization runs before the bare-minus normalization.
    assert "caret-exponent" in codes


def test_explicit_caret_exponent_after_an_article_still_fires() -> None:
    # The article exemption covers the bare form only (gr695731): a caret
    # asks for an exponent outright, as with `K^-12`.
    sentence = "The response follows the V^-1 term."
    assert any("ascii-minus-exponent" in w for w in lint_notation(sentence))
    out, _codes = normalize_notation(sentence)
    assert out == "The response follows the V⁻¹ term."


def test_fully_canon_compliant_sentence_produces_no_warnings() -> None:
    assert lint_notation(_CLEAN_SENTENCE) == []


# ── normalize_notation: deterministic fixes ─────────────────────────────

# (input, expected_output, expected_applied_codes) -- one row per
# mechanically-unambiguous rule, plus a combined/idempotence/no-touch
# corpus below.
_NORMALIZE_CASES: list[tuple[str, str, list[str]]] = [
    (
        "The defect density reaches 4,600 per cm2.",
        "The defect density reaches 4600 per cm2.",
        ["digit-grouping"],
    ),
    (
        "The defect density reaches 1,234,567 per cm2.",
        "The defect density reaches 1234567 per cm2.",
        ["digit-grouping"],
    ),
    (
        "Mobility reaches 10^5 cm^2 V^-1 s^-1",
        "Mobility reaches 10⁵ cm² V⁻¹ s⁻¹.",
        ["caret-exponent", "no-terminal-period"],
    ),
    (
        "Conductivity was 4.6 x 10 S per cm.",
        "Conductivity was 4.6×10 S per cm.",
        ["ascii-multiplication"],
    ),
    (
        "The defect density reaches 4.6e-6 per cm2.",
        "The defect density reaches 4.6×10⁻⁶ per cm2.",
        ["e-notation"],
    ),
    (
        "The gap is 25 +/- 2 K.",
        "The gap is 25 ± 2 K.",
        ["ascii-plusminus"],
    ),
    (
        "The gap is 25 +- 2 K.",
        "The gap is 25 ± 2 K.",
        ["ascii-plusminus"],
    ),
    (
        "A dose of 50 ug was applied.",
        "A dose of 50 µg was applied.",
        ["ascii-micro"],
    ),
    (
        "The IC50 was reported in ug/mL.",
        "The IC50 was reported in µg/mL.",
        ["ascii-micro"],
    ),
    (
        "The complex binds at 5 micromolar concentration.",
        "The complex binds at 5 µM concentration.",
        ["ascii-micro"],
    ),
    (
        # a hyphen between value and name is a compound adjective, kept
        "Entropy penalty per bond on 1-micrometre colloids is -14.6R.",
        "Entropy penalty per bond on 1-µm colloids is -14.6R.",
        ["ascii-micrometre"],
    ),
    (
        "Annealing was carried out at 25 degrees C.",
        "Annealing was carried out at 25 °C.",
        ["ascii-degrees"],
    ),
    (
        "Annealing was carried out at 25 deg C.",
        "Annealing was carried out at 25 °C.",
        ["ascii-degrees"],
    ),
    (
        "Sheet resistance is 50 Ohm per square.",
        "Sheet resistance is 50 Ω per square.",
        ["ascii-ohm"],
    ),
    (
        "Sheet resistance is 50 kOhm per square.",
        "Sheet resistance is 50 kΩ per square.",
        ["ascii-ohm"],
    ),
    (
        "The bond length is 1.5 Angstrom.",
        "The bond length is 1.5 Å.",
        ["ascii-angstrom"],
    ),
    (
        "The film is 500 micrometer thick.",
        "The film is 500 µm thick.",
        ["ascii-micrometre"],
    ),
    (
        "The film is 500 micron thick.",
        "The film is 500 µm thick.",
        ["ascii-micrometre"],
    ),
    (
        "The film is 500 um thick.",
        "The film is 500 µm thick.",
        ["ascii-micrometre"],
    ),
    (
        "Binding to C$_{60}$ is observed",
        "Binding to C₆₀ is observed.",
        ["tex-residue", "no-terminal-period"],
    ),
    (
        "Mobility reaches 10$^{2}$",
        "Mobility reaches 10².",
        ["tex-residue", "no-terminal-period"],
    ),
    (
        "Mobility is quoted in cm2 V-1 s-1.",
        "Mobility is quoted in cm2 V⁻¹ s⁻¹.",
        ["ascii-minus-exponent"],
    ),
    (
        "DFT predicts a 1.2 eV band gap",
        "DFT predicts a 1.2 eV band gap.",
        ["no-terminal-period"],
    ),
    (
        "The resin gold capacity was 300-800 mg/g.",
        "The resin gold capacity was 300–800 mg/g.",
        ["hyphen-numeric-range"],
    ),
    (
        "Antennae provide a 1.61x U/V selectivity gain.",
        "Antennae provide a 1.61× U/V selectivity gain.",
        ["ascii-x-multiplier"],
    ),
    (
        "Switches show a 10-100x stiffness ratio.",
        "Switches show a 10–100× stiffness ratio.",
        ["hyphen-numeric-range", "ascii-x-multiplier"],
    ),
    (
        "The bulk modulus spans 9 GPa-12 GPa across samples.",
        "The bulk modulus spans 9–12 GPa across samples.",
        ["range-unit-repeated"],
    ),
]


def test_normalize_notation_applies_each_rule() -> None:
    for sentence, expected_output, expected_codes in _NORMALIZE_CASES:
        out, codes = normalize_notation(sentence)
        assert out == expected_output, (sentence, out, expected_output)
        assert codes == expected_codes, (sentence, codes, expected_codes)


def test_normalize_notation_empty_string_returns_empty() -> None:
    assert normalize_notation("") == ("", [])


def test_normalize_notation_never_raises_on_odd_input() -> None:
    for s in ["\x00", "}{[", "\\" * 50, "^" * 50, "/" * 20, "a" * 5000]:
        out, codes = normalize_notation(s)
        assert isinstance(out, str)
        assert isinstance(codes, list)


def test_normalize_notation_leaves_two_denominator_solidus_alone() -> None:
    # Which factor moves under the exponent is a judgment call -- never
    # mechanically rewritten.
    sentence = "Mobility reaches 10 cm²/Vs at 300 K."
    out, codes = normalize_notation(sentence)
    assert out == sentence
    assert codes == []


def test_normalize_notation_leaves_letter_subscripts_and_superscripts_alone() -> None:
    # K_d, E_g, ΔG_aq, R_Q, 2^N -- canon v2 keeps these ASCII.
    for sentence in [
        "K_d for the complex is 3 nM.",
        "E_g increases with strain.",
        "ΔG_aq favors the bound state.",
        "R_Q sets the resistance quantum.",
        "Conductance scales as 2^N with system size.",
    ]:
        out, codes = normalize_notation(sentence)
        assert out == sentence, sentence
        assert codes == [], (sentence, codes)


def test_normalize_notation_leaves_ending_question_bang_colon_alone() -> None:
    for sentence in [
        "Does this hold at 300 K?",
        "The gap closes entirely!",
        "Findings for review:",
    ]:
        out, codes = normalize_notation(sentence)
        assert out == sentence
        assert "no-terminal-period" not in codes


def test_normalize_notation_does_not_double_count_combined_micro_rule() -> None:
    # Both the 'ug' sub-rule and the 'micro<unit>' sub-rule fire in one
    # sentence -- 'ascii-micro' must still appear exactly once.
    out, codes = normalize_notation(
        "A 50 ug dose at 5 micromolar concentration was applied."
    )
    assert codes.count("ascii-micro") == 1
    assert "µg" in out and "µM" in out


def test_normalize_notation_idempotent_over_corpus() -> None:
    corpus = [s for s, _, _ in _NORMALIZE_CASES] + [
        _CLEAN_SENTENCE,
        "Mobility reaches 10 cm²/Vs at 300 K.",
        "K_d for the complex is 3 nM.",
        "Conductance scales as 2^N with system size.",
        "The 5-8-5 defect pair is observed in the graphene lattice.",
        "",
    ]
    for sentence in corpus:
        first, _ = normalize_notation(sentence)
        second, _ = normalize_notation(first)
        assert second == first, sentence


def test_normalize_notation_never_truncates() -> None:
    # No individual rule in this module shrinks a matched span by more
    # than ~8 chars (the largest is a spelled-out word collapsing to a
    # 2-char SI-prefixed unit, e.g. 'micrometer' -> 'µm'); a generous
    # 20-char-per-sentence budget catches a real truncation bug (e.g. an
    # accidental slice) while tolerating legitimate respelling shrinkage.
    corpus = [s for s, _, _ in _NORMALIZE_CASES] + [_CLEAN_SENTENCE]
    for sentence in corpus:
        out, _ = normalize_notation(sentence)
        assert len(out) >= len(sentence) - 20, (sentence, out)


# ── wire-in: seed_claim_hub carries 'notation' ──────────────────────────


def test_seed_claim_hub_succeeds_and_carries_notation_key(store: Any) -> None:
    paper = seed_ref(store, title="Collins 2006", kind="paper")

    out = seed_claim_hub(
        store,
        sentence="Mobility reaches 10^5 cm^2 V^-1 s^-1 at 300 K.",
        scope={},
        supporters=[{"paper": paper, "role": "corroborates", "source_handle": "pc1"}],
    )

    assert out["attached"] == 1
    assert "notation" in out
    assert any("caret-exponent" in w for w in out["notation"])


def test_seed_claim_hub_clean_sentence_has_no_notation_warnings(store: Any) -> None:
    paper = seed_ref(store, title="Novoselov 2007", kind="paper")

    out = seed_claim_hub(
        store,
        sentence=_CLEAN_SENTENCE,
        scope={},
        supporters=[{"paper": paper, "role": "corroborates"}],
    )

    assert out["notation"] == []


# ── wire-in: refine_claim_sentence carries 'notation' ───────────────────


def test_refine_claim_sentence_succeeds_and_carries_notation_key(store: Any) -> None:
    claim = CanonicalClaim(
        sentence="Pd/C catalyzes Suzuki coupling at room temperature.",
        scope={"material": "Pd/C"},
    )
    hub = mint_hub(store, claim)

    result = refine_claim_sentence(
        store, hub, "The defect density reaches 4,600 per cm2."
    )

    assert result["hub_ref_id"] == hub
    assert "notation" in result
    assert any("digit-grouping" in w for w in result["notation"])


def test_refine_claim_sentence_clean_sentence_has_no_notation_warnings(
    store: Any,
) -> None:
    claim = CanonicalClaim(
        sentence="Pd/C catalyzes Suzuki coupling at room temperature.",
        scope={"material": "Pd/C"},
    )
    hub = mint_hub(store, claim)

    result = refine_claim_sentence(store, hub, _CLEAN_SENTENCE)

    assert result["notation"] == []


# ── authored-prose lint (memory titles and bodies) ──────────────────────────


def test_authored_lint_names_token_per_finding() -> None:
    from precis.taproot.notation import lint_authored_notation

    hits = lint_authored_notation("Area is 3 cm^2 here.\nThe hybrid is $sp^2$ carbon.")
    pairs = {(code, tok) for code, tok, _ in hits}
    assert ("caret-exponent", "cm^2") in pairs
    assert ("tex-residue", "$sp^2$") in pairs


def test_authored_lint_skips_quotes_code_display_math_paths_dates() -> None:
    from precis.taproot.notation import lint_authored_notation

    text = (
        'The paper says "3 cm^2" and “4,600 rows”.\n'
        "> quoted 5 x 10^4\n"
        "$$\nE = a^2\n$$\n"
        "```\nx^2 $HOME\n```\n"
        "Inline `y^2`, src/precis/a_b.py::f, 2026-08-22, https://x.org/a^2, $25.\n"
    )
    assert lint_authored_notation(text) == []


@pytest.mark.parametrize(
    "entry",
    [
        "10.1038/s41467-019-09793-8 — Atomically defined angstrom-scale all-carbon junctions",
        "- `10.1038/s41467-019-09793-8` — Atomically defined angstrom-scale all-carbon junctions",
        "1. https://doi.org/10.1038/s41467-019-09793-8 — Atomically defined angstrom-scale junctions",
        "- Atomically defined angstrom-scale all-carbon junctions, Nat Commun 2019 "
        "(10.1038/s41467-019-09793-8)",
    ],
)
def test_authored_lint_skips_doi_entries_and_keeps_prose_offsets(entry: str) -> None:
    from precis.taproot.notation import lint_authored_notation_spans

    text = f"{entry}\nThe bond length is 2 angstrom."
    start = text.rindex("angstrom")
    assert lint_authored_notation_spans(text) == [
        ("ascii-angstrom", "angstrom", start, start + len("angstrom"))
    ]


def test_authored_lint_keeps_prose_that_mentions_a_doi() -> None:
    from precis.taproot.notation import lint_authored_notation

    text = "See 10.1038/s41467-019-09793-8 — the bond length is 2 angstrom."
    assert [code for code, _, _ in lint_authored_notation(text)] == ["ascii-angstrom"]


def test_authored_lint_exempts_iso_dates_from_range_detection() -> None:
    # gr688911: a full ISO date is a name, not a range endpoint, and the
    # canon asks for ISO dates -- the detector must never push an agent
    # toward '20 Oct' just to clear AUDIT:notation. The exemption is
    # _ISO_DATE_RE in mask_unauthored (0a1e7621c); this pins the spec cases.
    from precis.taproot.notation import lint_authored_notation

    assert lint_authored_notation("Window: 2026-10-20.") == []
    assert lint_authored_notation("Window: 2026-10-20 to 2026-10-22.") == []
    # An ISO date range with an en dash separator is already canonical.
    assert lint_authored_notation("Window: 2026-10-20\u20132026-10-22.") == []
    # An ISO datetime starts with the date token.
    assert lint_authored_notation("Stamped 2026-10-20T19:00:00Z at mint.") == []


def test_authored_lint_iso_exemption_keeps_real_ranges_flagged() -> None:
    # gr688911 comment 2: only the \d{4}-\d{2}-\d{2} token is exempt. A
    # yearless '10-20' and a decimal '0.4-0.5' keep their unit and their
    # hyphen-range flag, even on the same line as an ISO date.
    from precis.taproot.notation import lint_authored_notation

    hits = lint_authored_notation("Runs 10-20 nm at RT.")
    assert [(code, token) for code, token, _ in hits] == [
        ("hyphen-numeric-range", "10-20")
    ]
    hits = lint_authored_notation("Bandgap 0.4-0.5 eV here.")
    assert [(code, token) for code, token, _ in hits] == [
        ("hyphen-numeric-range", "0.4-0.5")
    ]
    hits = lint_authored_notation("Cutover 2026-10-20, window 10-20 nm.")
    assert [(code, token) for code, token, _ in hits] == [
        ("hyphen-numeric-range", "10-20")
    ]


def test_authored_lint_flags_multiline_free_text_but_not_multiline_math() -> None:
    from precis.taproot.notation import lint_authored_notation

    assert lint_authored_notation("a $x^2\ny^2$ b") == []
    assert lint_authored_notation("") == []


@pytest.mark.parametrize("opening,closing", [('"', '"'), ("“", "”")])
@pytest.mark.parametrize("wrap", [" ", "\n"])
def test_authored_lint_exempts_wrapped_quoted_pattern_names(
    opening: str, closing: str, wrap: str
) -> None:
    from precis.taproot.notation import lint_authored_notation, mask_unauthored

    # gr688622: a verbatim pattern name must not retain AUDIT:notation.
    text = f"The pattern is {opening}800-900°C{wrap}graphenic floor{closing}."
    masked = mask_unauthored(text)
    assert len(masked) == len(text)
    assert masked.count("\n") == text.count("\n")
    assert lint_authored_notation(text) == []
    hits = lint_authored_notation(text + " Authored range: 600-700°C.")
    assert any(code == "hyphen-numeric-range" for code, _, _ in hits)
    assert not any("800" in (token or "") for _, token, _ in hits)


def test_authored_lint_does_not_exempt_unclosed_quote() -> None:
    from precis.taproot.notation import lint_authored_notation

    hits = lint_authored_notation('The pattern is "800-900°C\ngraphenic floor.')
    assert any(code == "hyphen-numeric-range" for code, _, _ in hits)


def test_authored_lint_never_reports_formula_ascii_subscript() -> None:
    from precis.taproot.notation import lint_authored_notation

    assert lint_authored_notation("C60 and H2O and B3LYP stay as written.") == []


def test_authored_lint_ignores_skill_section_selector() -> None:
    # gr674776: put(kind='memory', text='... precis-quest-help ~14.')
    # tagged AUDIT:notation for a section selector, not an approximation.
    from precis.taproot.notation import lint_authored_notation

    hits = lint_authored_notation(
        "Sections name chunks: precis-quest-help ~14, remember~7, me674763 ~2."
    )
    assert not any(code == "tilde-approximation" for code, _, _ in hits)


def test_authored_lint_still_flags_tilde_approximation() -> None:
    # td675489 review: `Size: ~19` is prose, not a selector.
    from precis.taproot.notation import lint_authored_notation

    hits = lint_authored_notation("Median crystallite size: ~19 nm.")
    assert any(code == "tilde-approximation" for code, _, _ in hits)


def test_spans_index_the_flagged_token_and_skip_quotes_code_math() -> None:
    from precis.taproot.notation import lint_authored_notation_spans

    text = (
        'Quoted "3 cm^2" stays exempt.\n'
        "Inline `y^2` stays exempt.\n"
        "$$\nE = a^2\n$$\n"
        "Area is 3 cm^2 here.\n"
    )
    hits = lint_authored_notation_spans(text)
    assert [(code, token) for code, token, _, _ in hits] == [("caret-exponent", "cm^2")]
    _code, token, start, end = hits[0]
    assert text[start:end] == token == "cm^2"
    assert start == text.index("cm^2", text.index("Area"))


@pytest.mark.parametrize(
    "separator", list("\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029") + ["\r\n"]
)
def test_authored_notation_spans_exclude_line_separators(separator: str) -> None:
    from precis.taproot.notation import (
        lint_authored_notation,
        lint_authored_notation_spans,
    )

    text = f"Area is 3 cm^2{separator}Volume is 4 cm^3"
    assert [token for _, token, _ in lint_authored_notation(text)] == ["cm^2", "cm^3"]
    assert lint_authored_notation_spans(text) == [
        ("caret-exponent", token, text.index(token), text.index(token) + len(token))
        for token in ("cm^2", "cm^3")
    ]
