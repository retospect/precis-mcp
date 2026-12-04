"""``kind='measure'`` and the Build B reads of the measures substrate
(docs/backlog/measures-substrate.md, "Build B: how agents reach measures"):
SI-stored values shown in a display unit, ``best_measure`` / ``measures_census`` /
``search_measures``, the handler's get and range-and-conditions search, and the
quest ``view='measures'``. Real PG (the ``store`` fixture); the display rules
are pure and need no DB.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from precis.computed_sources import (
    build_external_source,
    contract_fingerprint,
    verify_source,
)
from precis.dispatch import Hub
from precis.errors import BadInput, NotFound, Unsupported
from precis.handlers.measure import MeasureHandler, parse_query
from precis.handlers.quest import QuestHandler
from precis.store import Store
from precis.store._measures_ops import (
    ConditionFilter,
    MeasureAnchor,
    MeasureSpec,
    row_interval,
)
from precis.taxonomy.measure_units import (
    NeedsMolarMass,
    display_numbers,
    format_value,
    make_converter,
    to_canonical,
    validate_display_unit,
)
from precis.taxonomy.nodes import slugify, validate_taxon_meta
from tests.workers._helpers import seed_chunk, seed_ref

# ── pure: display rules ────────────────────────────────────────────────────


class TestDisplay:
    def test_display_unit_wins(self) -> None:
        assert format_value(1.4e-10, canonical_unit="m", display_unit="Å") == "1.4 Å"

    def test_no_display_unit_takes_an_automatic_prefix(self) -> None:
        assert format_value(1.4e-10, canonical_unit="m") == "140 pm"

    def test_percent_only_when_the_display_unit_says_so(self) -> None:
        assert format_value(0.95, canonical_unit="1", display_unit="%") == "95 %"
        assert format_value(0.95, canonical_unit="1") == "0.95"

    def test_affine_units_display_as_absolute(self) -> None:
        assert format_value(298.15, canonical_unit="K", display_unit="°C") == "25 °C"

    def test_explicit_unit_overrides_display_unit(self) -> None:
        got = format_value(1.4e-10, canonical_unit="m", display_unit="Å", unit="nm")
        assert got == "0.14 nm"

    def test_energy_shows_in_ev(self) -> None:
        assert (
            format_value(1.602176634e-19, canonical_unit="J", display_unit="eV")
            == "1 eV"
        )

    def test_entropy_shows_in_multiples_of_the_boltzmann_constant(self) -> None:
        # gr721110: ΔS reported as ΔS/k_B keeps that printed scale while the
        # value stays stored as J/K.
        assert (
            format_value(
                1.380649e-23, canonical_unit="J/K", display_unit="boltzmann_constant"
            )
            == "1 boltzmann_constant"
        )
        assert to_canonical(2, "boltzmann_constant", "J/K") == pytest.approx(
            2 * 1.380649e-23, rel=1e-12, abs=0
        )

    def test_ph_is_never_prefixed_or_converted(self) -> None:
        assert format_value(0.001, canonical_unit="pH") == "0.001 pH"
        with pytest.raises(BadInput, match="logarithmic"):
            make_converter("pH", "1")
        with pytest.raises(BadInput, match="logarithmic"):
            make_converter("1", "dB")

    def test_unitless_canonical_stays_bare(self) -> None:
        assert format_value(3.0, canonical_unit=None) == "3"
        assert format_value(0.5, canonical_unit="1/s") == "0.5 1/s"

    def test_a_dimensionless_display_unit_scales_a_unitless_stored_number(
        self,
    ) -> None:
        # gr728612: a fraction on a measurand with no canonical unit reads
        # through a dimensionless display unit — x100 for % — never an
        # unscaled '%' suffix on the stored number.
        assert format_value(0.001, canonical_unit=None, display_unit="%") == "0.1 %"
        nums, label = display_numbers([0.001], canonical_unit=None, display_unit="%")
        assert nums == pytest.approx([0.1]) and label == "%"

    def test_a_non_dimensionless_display_unit_on_a_unitless_row_is_dropped(
        self,
    ) -> None:
        # it must not print the stored number with a unit it does not carry
        assert format_value(3.0, canonical_unit=None, display_unit="m") == "3"

    def test_an_explicit_unit_on_a_unitless_row_scales_or_refuses(self) -> None:
        assert format_value(0.001, canonical_unit=None, unit="%") == "0.1 %"
        with pytest.raises(BadInput):
            format_value(3.0, canonical_unit=None, unit="m")

    def test_a_wrong_kind_of_explicit_unit_is_refused_naming_both(self) -> None:
        with pytest.raises(BadInput, match="'V'.*'m'|'m'.*'V'"):
            format_value(1.4e-10, canonical_unit="m", unit="V")

    def test_a_stale_display_unit_falls_back_to_si(self) -> None:
        got = format_value(1.4e-10, canonical_unit="m", display_unit="V")
        assert got == "140 pm"

    def test_an_interval_shares_one_unit(self) -> None:
        nums, label = display_numbers([1e-9, 2e-6], canonical_unit="m")
        assert label == "µm" and nums == pytest.approx([0.001, 2.0])

    def test_a_bound_stored_in_low_or_high_has_an_interval(self) -> None:
        assert row_interval({"value_form": "lower_bound", "value_low": 0.8}) == (
            0.8,
            float("inf"),
        )
        assert row_interval({"value_form": "upper_bound", "value_high": 0.8}) == (
            float("-inf"),
            0.8,
        )

    def test_to_canonical_covers_the_pilot_cases(self) -> None:
        assert to_canonical(1.4, "Å", "m") == pytest.approx(1.4e-10)
        assert to_canonical(95, "%", "1") == pytest.approx(0.95)
        assert to_canonical(25, "°C", "K") == pytest.approx(298.15)
        assert to_canonical(10, "mA cm⁻²", "A m⁻²") == pytest.approx(100.0)
        assert to_canonical(1, "eV", "J") == pytest.approx(1.602176634e-19)
        with pytest.raises(BadInput, match="no canonical unit"):
            to_canonical(1, "m", None)


class TestHartreeSpelling:
    def test_ha_converts_energy_and_uncertainty(self) -> None:
        conv = make_converter("Ha", "eV")
        assert conv.value(-2.0) == pytest.approx(-54.42277249)
        assert conv.scale == pytest.approx(27.211386245)
        assert to_canonical(1.0, "Ha", "J") == pytest.approx(4.359744722e-18, rel=1e-9)
        assert format_value(1.0, canonical_unit="hartree", unit="Ha") == "1 Ha"

    def test_ha_keeps_energy_dimensions_and_case(self) -> None:
        with pytest.raises(BadInput, match="'Ha'"):
            make_converter("Ha", "m²")
        assert to_canonical(1.0, "ha", "m²") == pytest.approx(10000.0)


class TestPrintedPowerOfTen:
    """gr719630: a leading printed power of ten (``10⁻⁵/°C``) is a scale the
    value is read through, not part of the unit — pint refuses a scaling
    factor inside a unit expression, so make_converter strips it and folds
    it into the conversion."""

    def test_the_gripe_case_converts_to_per_kelvin(self) -> None:
        conv = make_converter("10⁻⁵/°C", "1/K")
        assert conv.value(1.3) == pytest.approx(1.3e-5)
        assert conv.scale == pytest.approx(1e-5)
        assert to_canonical(1.3, "10⁻⁵/°C", "1/K") == pytest.approx(1.3e-5)

    def test_the_printed_spellings_all_read(self) -> None:
        for printed in ("10^-5 /°C", "x10⁻⁵/°C", "×10⁻⁵/°C", "10⁻⁵ °C⁻¹"):
            conv = make_converter(printed, "1/K")
            assert conv.value(1.3) == pytest.approx(1.3e-5), printed

    def test_a_bare_scale_reads_as_dimensionless(self) -> None:
        conv = make_converter("10⁻⁵", "1")
        assert conv.value(2.0) == pytest.approx(2e-5)

    def test_unscaled_units_are_untouched(self) -> None:
        assert make_converter("1/°C", "1/K").value(1.3) == pytest.approx(1.3)
        assert make_converter("mm", "m").value(2.0) == pytest.approx(0.002)

    def test_the_dimension_match_still_refuses_naming_both(self) -> None:
        with pytest.raises(BadInput, match="'10⁻⁵/°C'.*'m'"):
            make_converter("10⁻⁵/°C", "m")

    def test_a_basis_label_on_a_scaled_unit_survives(self) -> None:
        conv = make_converter("10^-3 mg_cat⁻¹", "kg⁻¹")
        # 2e-3 per mg is 2e-3 × 1e6 per kg — the scale and the unit both land
        assert conv.value(2.0) == pytest.approx(2000.0)
        assert conv.label == "cat"

    def test_a_scaled_currency_keeps_the_scale(self) -> None:
        conv = make_converter("x10^3 USD/t", "USD/t")
        assert conv.value(2.0) == pytest.approx(2000.0)
        assert conv.scale == pytest.approx(1000.0)

    def test_a_scaled_canonical_spelling_keeps_identity(self) -> None:
        # td733068: '10⁻⁵/K' is a legal canonical_unit on a taxon without
        # an si_vector — reported and canonical spelled the same way is
        # identity, not a pint parse of the scale.
        conv = make_converter("10⁻⁵/K", "10⁻⁵/K")
        assert conv.value(1.3) == pytest.approx(1.3)
        assert conv.scale == pytest.approx(1.0)

    def test_a_plain_report_converts_into_a_scaled_canonical(self) -> None:
        # the canonical '10⁻⁵/K' stores multiples of 1e-5/K
        conv = make_converter("1/K", "10⁻⁵/K")
        assert conv.value(1.3e-5) == pytest.approx(1.3)
        conv = make_converter("10⁻³/K", "10⁻⁵/K")
        assert conv.value(1.3) == pytest.approx(130.0)

    def test_an_underflowing_scale_is_refused_not_zeroed(self) -> None:
        # td733068: 10^-400 underflows to 0.0 — accepting it would zero
        # every value and uncertainty, so the text is left for pint to
        # refuse.
        with pytest.raises(BadInput):
            make_converter("10^-400/°C", "1/K")

    def test_an_unrepresentable_scale_ratio_is_refused(self) -> None:
        # td733068 review: each factor passes _strip_power_of_ten alone,
        # but 1e-200 / 1e200 underflows the ratio to 0.0 (silently
        # zeroing the reading and its uncertainty) and the reverse
        # overflows it to an infinite slope.
        with pytest.raises(BadInput, match="not representable"):
            make_converter("10^-200/K", "10^200/K")
        with pytest.raises(BadInput, match="not representable"):
            make_converter("10^200/K", "10^-200/K")

    def test_the_scale_multiplies_an_affine_reading_not_its_kelvin(self) -> None:
        # td733068: 1.3 in units of 10^2 °C is 130 °C = 403.15 K — the
        # scale applies to the reading before pint's offset conversion,
        # never to the converted magnitude (27445 K was the bug).
        conv = make_converter("10^2 °C", "K")
        assert conv.value(1.3) == pytest.approx(403.15)
        assert conv.scale == pytest.approx(100.0)
        # and the delta path: a scaled temperature DIFFERENCE is plain
        assert make_converter("10^2 °C", "K", delta=True).value(1.3) == pytest.approx(
            130.0
        )

    def test_the_uncertainty_slope_ignores_the_affine_offset(self) -> None:
        # td733068 review on gr719630: the slope was conv(1.0) - conv(0.0)
        # — for '10^-14 °C' both points round to 273.15 K, so a stored
        # uncertainty went silently to zero. The slope is a delta
        # quantity: the offset is never evaluated.
        conv = make_converter("10^-14 °C", "K")
        assert conv.scale == pytest.approx(1e-14, abs=0.0)
        # mirrored: a scaled Kelvin reading under a °C canonical loses
        # the same way on the old formula (both points ~ -273.15)
        assert make_converter("10^-14 K", "°C").scale == pytest.approx(1e-14, abs=0.0)
        # and the affine slope itself still folds the scale: a '10^2 °C'
        # uncertainty is 100 K
        assert make_converter("10^2 °C", "K").scale == pytest.approx(100.0)

    def test_a_scale_on_a_logarithmic_unit_is_refused(self) -> None:
        # td733068: '10^2 pH' stripped to 'pH' must not pass as a scaled
        # identity — pH never converts and never takes a prefix.
        with pytest.raises(BadInput, match="logarithmic"):
            make_converter("10^2 pH", "pH")
        with pytest.raises(BadInput, match="logarithmic"):
            make_converter("pH", "10^2 pH")
        assert make_converter("pH", "pH").value(7.0) == pytest.approx(7.0)


class TestPutPrintedScale:
    """The put path stores the literal and reported_unit verbatim and the
    canonical value folded through the printed scale (gr719630)."""

    def test_put_keeps_the_printing_and_stores_si(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        w["alpha"] = _taxon(
            store, "thermal expansion coefficient", unit="1/K", parent=w["start"]
        )
        run = _put(store, w, "alpha", "∼1.3", unit="10⁻⁵/°C", value_err=0.1)
        row = store.measure_detail(run.output_id)
        assert row["literal"] == "∼1.3"
        assert row["reported_unit"] == "10⁻⁵/°C"
        assert row["value_num"] == pytest.approx(1.3e-5)
        assert row["value_err"] == pytest.approx(1e-6)
        assert row["meta"]["conversion"] == {"from": "10⁻⁵/°C", "to": "1/K"}


class TestMolarBridge:
    """gr506762 subset-5d + gr726882: the Avogadro bridge admits only an
    exact ``<energy>/mol`` reported unit against a per-particle canonical
    — ``eV``/``meV`` on the ``molar_bridge`` opt-in, a bare ``J`` by
    default (it is the SI storage unit for energies, per-particle like
    ``eV``)."""

    def test_kj_per_mol_to_ev_needs_the_opt_in(self) -> None:
        with pytest.raises(BadInput):
            make_converter("kJ/mol", "eV")
        conv = make_converter("kJ/mol", "eV", molar_bridge=True)
        assert conv.value(96.485) == pytest.approx(1.0, abs=1e-3)
        conv = make_converter("kcal/mol", "eV", molar_bridge=True)
        assert conv.value(1.0) == pytest.approx(0.04336, rel=1e-3)

    def test_kcal_per_mol_under_a_j_canonical_converts_by_default(self) -> None:
        # gr726882: a J canonical is the SI storage unit for energies,
        # per-particle like eV, so kcal mol⁻¹ on it divides by Avogadro
        # with no opt-in (put(kind='measure') has no bridge flag).
        conv = make_converter("kcal mol⁻¹", "J")
        assert conv.value(1.17) == pytest.approx(1.17 * 4184 / 6.02214076e23, abs=0)
        conv = make_converter("kJ/mol", "J")
        assert conv.value(96.485) == pytest.approx(1.602e-19, rel=1e-3, abs=0)
        # the uncertainty slope is the same constant
        assert conv.scale == pytest.approx(1000 / 6.02214076e23, abs=0)

    def test_a_j_canonical_reads_back_as_per_mol(self) -> None:
        # the mirror: display calls make_converter(canonical, target),
        # so a stored per-particle J value shows in kcal/mol through
        # Avogadro the other way.
        conv = make_converter("J", "kcal/mol")
        assert conv.value(1.602176634e-19) == pytest.approx(96485 / 4184, rel=1e-3)

    def test_kcal_per_mol_display_unit_is_valid_on_a_j_canonical(self) -> None:
        validate_display_unit("kcal/mol", "J")
        with pytest.raises(BadInput):
            validate_display_unit("kcal/mol", "eV")

    def test_per_mol_under_a_hartree_canonical_still_refuses(self) -> None:
        # Ha is per-particle like eV but is not in the bridge set: no
        # silent convention pick.
        with pytest.raises(BadInput):
            make_converter("kcal/mol", "Ha")

    def test_mol_per_energy_canonical_still_refuses(self) -> None:
        # kJ/mol under a total-energy kJ canonical is not the
        # per-particle pair — refused even with the opt-in.
        with pytest.raises(BadInput):
            make_converter("kJ/mol", "kJ", molar_bridge=True)

    def test_energy_per_mol_per_kelvin_still_refuses(self) -> None:
        # J/(mol K) is energy per amount per temperature — outside the
        # bridge's exact energy/mol shape, even under J/K.
        with pytest.raises(BadInput):
            make_converter("J/(mol K)", "J/K", molar_bridge=True)

    def test_mass_amount_bridge_still_needs_a_molar_mass(self) -> None:
        with pytest.raises(NeedsMolarMass):
            make_converter("mg", "mol")


class TestDisplayUnitKey:
    def test_same_dimension_is_accepted(self) -> None:
        meta = validate_taxon_meta({"canonical_unit": "m", "display_unit": "Å"})
        assert meta["display_unit"] == "Å"
        validate_taxon_meta({"canonical_unit": "1", "display_unit": "%"})
        validate_taxon_meta({"canonical_unit": "K", "display_unit": "°C"})

    def test_another_dimension_is_refused(self) -> None:
        with pytest.raises(BadInput, match="different dimension"):
            validate_taxon_meta({"canonical_unit": "m", "display_unit": "s"})

    def test_a_non_pint_canonical_allows_only_itself(self) -> None:
        validate_taxon_meta({"canonical_unit": "USD", "display_unit": "USD"})
        with pytest.raises(BadInput, match="identical"):
            validate_taxon_meta({"canonical_unit": "USD", "display_unit": "EUR"})
        validate_taxon_meta({"canonical_unit": "pH", "display_unit": "pH"})
        with pytest.raises(BadInput, match="logarithmic"):
            validate_taxon_meta({"canonical_unit": "pH", "display_unit": "m"})

    def test_it_is_only_checked_once_canonical_unit_is_set(self) -> None:
        validate_taxon_meta({"display_unit": "Å"})  # merged and re-checked later

    def test_a_named_constant_keeps_the_printed_scale(self) -> None:
        # gr721110: an entropy reported as ΔS/k_B was forced into a
        # dimensionless ratio because the parser refused the display unit.
        meta = validate_taxon_meta(
            {
                "dimension_kind": "si",
                "si_vector": "2,1,-2,0,-1,0,0",
                "canonical_unit": "J/K",
                "display_unit": "boltzmann_constant",
            }
        )
        assert meta["display_unit"] == "boltzmann_constant"

    def test_a_named_constant_of_another_dimension_is_refused(self) -> None:
        with pytest.raises(BadInput, match="different dimension"):
            validate_taxon_meta(
                {"canonical_unit": "m", "display_unit": "boltzmann_constant"}
            )

    def test_type_and_emptiness(self) -> None:
        with pytest.raises(BadInput, match="unit string"):
            validate_taxon_meta({"display_unit": 3})
        with pytest.raises(BadInput, match="non-empty"):
            validate_display_unit("  ", "m")


# ── pure: the q= grammar ───────────────────────────────────────────────────


class TestParseQuery:
    def test_terms_and_words(self) -> None:
        conds, text = parse_query("product=NH3 potential<-0.5 Cu NWA")
        assert conds == [
            ConditionFilter("product", "=", text="NH3"),
            ConditionFilter("potential", "<", value=-0.5),
        ]
        assert text == "Cu NWA"

    def test_a_unit_glued_or_as_the_next_word(self) -> None:
        conds, text = parse_query("potential<-0.5V temperature>300 K Cu")
        assert conds == [
            ConditionFilter("potential", "<", value=-0.5, unit="V"),
            ConditionFilter("temperature", ">", value=300.0, unit="K"),
        ]
        assert text == "Cu"

    def test_a_subject_word_after_a_number_is_not_swallowed_as_a_unit(self) -> None:
        conds, text = parse_query("potential<-0.5 nanowire")
        assert conds == [ConditionFilter("potential", "<", value=-0.5)]
        assert text == "nanowire"

    def test_quoted_text_value_with_a_space(self) -> None:
        conds, _ = parse_query('hardware="M2 Ultra"')
        assert conds == [ConditionFilter("hardware", "=", text="M2 Ultra")]

    def test_inclusive_operators_and_unicode_minus(self) -> None:
        conds, _ = parse_query("potential>=−0.9 V")
        assert conds == [ConditionFilter("potential", ">=", value=-0.9, unit="V")]
        conds, _ = parse_query("potential<–0.5 V")
        assert conds == [ConditionFilter("potential", "<", value=-0.5, unit="V")]

    def test_a_bound_on_text_is_refused(self) -> None:
        with pytest.raises(BadInput, match="need a number"):
            parse_query("product>NH3")

    def test_empty(self) -> None:
        assert parse_query(None) == ([], "")
        assert parse_query("  ") == ([], "")


# ── builders ───────────────────────────────────────────────────────────────

CHUNK_TEXT = "Faradaic efficiency 95% at -0.5 V vs RHE; bond 1.4 Å; decode 38.5."


def _taxon(
    store: Store,
    name: str,
    *,
    unit: str | None = None,
    display: str | None = None,
    higher: bool | None = None,
    required: list[str] | None = None,
    parent: int | None = None,
    condition: str | None = None,
) -> int:
    meta: dict[str, Any] = {
        "name": name,
        "norm_name": name.lower(),
        "slug": slugify(name),
        "definition": f"{name}.",
        "aliases": [],
        "status": "proposed",
    }
    if unit is not None:
        meta["canonical_unit"] = unit
    if display is not None:
        meta["display_unit"] = display
    if higher is not None:
        meta["higher_is_better"] = higher
    if required is not None:
        meta["required_conditions"] = required
    if condition is not None:
        meta["condition"] = condition
    ref = store.insert_ref(kind="taxon", slug=None, title=name, meta=meta)
    if parent is not None:
        store.add_link(src_ref_id=ref.id, dst_ref_id=parent, relation="specialises")
    return ref.id


@pytest.fixture
def w(store: Store) -> dict[str, Any]:
    """Pilot-shaped SI taxa under a ``measurand`` start node, a quest tree
    (quest <- sub-quest <- paper; a second paper serves the quest directly; a
    third serves nothing) and a chunk of printed numbers."""
    start = _taxon(store, "measurand")
    d: dict[str, Any] = {"start": start}
    d["fe"] = _taxon(
        store,
        "Faradaic efficiency",
        unit="1",
        display="%",
        higher=True,
        required=["product", "potential"],
        parent=start,
    )
    d["yield_geo"] = _taxon(
        store,
        "product yield rate per geometric area",
        unit="mol s⁻¹ m⁻²",
        display="µmol h⁻¹ cm⁻²",
        higher=True,
        required=["product"],
        parent=start,
    )
    d["u_l"] = _taxon(
        store, "limiting potential", unit="V", display="V", higher=False, parent=start
    )
    d["potential"] = _taxon(store, "potential", unit="V", display="V", parent=start)
    d["temperature"] = _taxon(
        store, "temperature", unit="K", display="°C", parent=start
    )
    d["product"] = _taxon(store, "reaction product", parent=start)
    d["bond"] = _taxon(store, "bond length", unit="m", display="Å", parent=start)
    d["cc_bond"] = _taxon(
        store, "C-C bond length", unit="m", display="Å", parent=d["bond"]
    )
    d["unranked"] = _taxon(store, "particle size", unit="m", parent=start)

    d["quest"] = store.insert_ref(kind="quest", slug=None, title="NO to N").id
    d["sub"] = store.insert_ref(kind="quest", slug=None, title="Cu routes").id
    store.add_link(src_ref_id=d["sub"], dst_ref_id=d["quest"], relation="serves")
    d["paper"] = seed_ref(store, title="Deep paper", kind="paper")
    d["paper2"] = seed_ref(store, title="Direct paper", kind="paper")
    d["stray"] = seed_ref(store, title="Unserving paper", kind="paper")
    store.add_link(src_ref_id=d["paper"], dst_ref_id=d["sub"], relation="serves")
    store.add_link(src_ref_id=d["paper2"], dst_ref_id=d["quest"], relation="serves")
    d["chunk"] = seed_chunk(store, ref_id=d["paper"], text=CHUNK_TEXT)
    return d


def _cond(
    w: dict[str, Any],
    key: str,
    literal: str,
    *,
    unit: str | None = None,
    label: str | None = None,
    ref: str | None = None,
    subject: int | None = None,
) -> MeasureSpec:
    return MeasureSpec(
        measurand_ref_id=w[key],
        literal=literal,
        subject_ref_id=subject or w["paper"],
        reported_unit=unit,
        reference=ref,
        value_text=literal
        if unit is None and literal[0] not in "-0123456789"
        else None,
        meta={"condition": label} if label else {},
    )


def _put(
    store: Store,
    w: dict[str, Any],
    key: str,
    literal: str,
    *,
    unit: str | None = None,
    subject: int | None = None,
    label: str | None = "Cu NWA",
    conds: tuple[MeasureSpec, ...] = (),
    **kw: Any,
) -> Any:
    spec = MeasureSpec(
        measurand_ref_id=w[key],
        literal=literal,
        subject_ref_id=subject or w["paper"],
        reported_unit=unit,
        subject=label,
        **kw,
    )
    return store.insert_measure(spec, list(conds), actor="reader", model="m1")


def _fe_run(
    store: Store, w: dict[str, Any], pct: str, volts: str, *, subject: int | None = None
) -> Any:
    return _put(
        store,
        w,
        "fe",
        pct,
        unit="%",
        subject=subject,
        conds=(
            _cond(w, "product", "NH3", label="product"),
            _cond(w, "potential", volts, unit="V", ref="RHE"),
        ),
        reference="RHE",
    )


def _by_id(rows: list[dict[str, Any]], mid: int) -> dict[str, Any]:
    (r,) = [x for x in rows if x["id"] == mid]
    return r


# ── store: best_measure / census / search ──────────────────────────────────


class TestBestMeasure:
    def test_rejected_winner_is_excluded_until_a_later_current_approval(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        fallback = _fe_run(store, w, "80", "-0.5")
        winner = _fe_run(store, w, "95", "-0.5")
        store.record_target_review(
            "measure", winner.output_id, actor="checker", verdict="rejected"
        )
        (group,) = store.best_measure(w["fe"], serving=w["quest"])
        assert group["n"] == 1
        assert group["best"]["id"] == fallback.output_id
        assert group["best"]["review_state"] == "unreviewed"

        store.record_target_review(
            "measure", winner.output_id, actor="checker", verdict="approved"
        )
        (group,) = store.best_measure(w["fe"], serving=w["quest"])
        assert group["n"] == 2
        assert group["best"]["id"] == winner.output_id
        assert group["best"]["review_state"] == "approved"

    @pytest.mark.parametrize("verdict", [None, "proposed"])
    def test_approval_does_not_outrank_a_better_eligible_value(
        self, store: Store, w: dict[str, Any], verdict: str | None
    ) -> None:
        approved = _fe_run(store, w, "80", "-0.5")
        winner = _fe_run(store, w, "95", "-0.5")
        store.record_target_review(
            "measure", approved.output_id, actor="checker", verdict="approved"
        )
        if verdict is not None:
            store.record_target_review(
                "measure", winner.output_id, actor="writer", verdict=verdict
            )
        (group,) = store.best_measure(w["fe"], serving=w["quest"])
        assert group["n"] == 2
        assert group["best"]["id"] == winner.output_id
        assert group["best"]["review_state"] == (verdict or "unreviewed")

    def test_a_stale_rejection_does_not_hide_the_value(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        # An asserted row remains eligible after losing its optional anchor;
        # its review becomes stale because the anchor is a covered field.
        run = _put(
            store,
            w,
            "u_l",
            "-0.5",
            unit="V",
            tier="asserted",
            anchor=MeasureAnchor(w["paper"], w["chunk"], "sentence", "s0"),
        )
        store.record_target_review(
            "measure", run.output_id, actor="checker", verdict="rejected"
        )
        with store.pool.connection() as conn:
            conn.execute("DELETE FROM chunks WHERE chunk_id = %s", (w["chunk"],))
        assert not store.reviews_for("measure", run.output_id)[0].current
        (group,) = store.best_measure(w["u_l"], serving=w["quest"])
        assert group["best"]["id"] == run.output_id
        assert group["best"]["review_state"] == "unreviewed"

    def test_newer_stale_approval_cannot_override_current_rejection(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        run = _fe_run(store, w, "95", "-0.5")
        store.record_target_review(
            "measure", run.output_id, actor="checker", verdict="rejected"
        )
        # Represent a later-arriving review of different content, as can
        # happen when a reviewer holds an older snapshot.
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO reviews (target_kind, target_id, actor, content_sha, verdict) "
                "VALUES ('measure', %s, 'late-checker', 'different-content', 'approved')",
                (run.output_id,),
            )
        reviews = store.reviews_for("measure", run.output_id)
        assert not reviews[0].current and reviews[1].current
        assert store.best_measure(w["fe"], serving=w["quest"]) == []

    @pytest.mark.parametrize("later_rejection", [False, True])
    def test_review_order_is_timestamp_then_id(
        self, store: Store, w: dict[str, Any], later_rejection: bool
    ) -> None:
        run = _fe_run(store, w, "95", "-0.5")
        with store.pool.connection() as conn:
            rejected = store.record_target_review(
                "measure", run.output_id, actor="checker", verdict="rejected", conn=conn
            )
            approved = store.record_target_review(
                "measure", run.output_id, actor="checker", verdict="approved", conn=conn
            )
            assert rejected.at == approved.at  # now() is transaction-stable
            if later_rejection:
                conn.execute(
                    "UPDATE reviews SET at = at + interval '1 second' WHERE review_id = %s",
                    (rejected.review_id,),
                )
        groups = store.best_measure(w["fe"], serving=w["quest"])
        if later_rejection:
            assert groups == []
        else:
            assert groups[0]["best"]["review_state"] == "approved"

    def test_faradaic_efficiency_ranks_per_product(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        # pilot gap: best FE ranked across products — a 98% toward NO2 must
        # not win the NH3 group's slot (and vice versa).
        nh3 = _fe_run(store, w, "61", "-0.9")
        no2 = _put(
            store,
            w,
            "fe",
            "98",
            unit="%",
            conds=(
                _cond(w, "product", "NO2", label="product"),
                _cond(w, "potential", "-0.5", unit="V", ref="RHE"),
            ),
            reference="RHE",
        )
        groups = store.best_measure(w["fe"], serving=w["quest"])
        assert {(g["by"].get("product"), g["best"]["id"]) for g in groups} == {
            ("NH3", nh3.output_id),
            ("NO2", no2.output_id),
        }

    def test_a_numeric_required_condition_does_not_split_the_group(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        _fe_run(store, w, "61", "-0.9")
        _fe_run(store, w, "95", "-0.5")
        (g,) = store.best_measure(w["fe"], serving=w["quest"])
        assert g["n"] == 2 and g["by"] == {"product": "NH3"}

    def test_picks_the_best_over_everything_serving_at_any_depth(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        deep = _fe_run(store, w, "61", "-0.9", subject=w["paper"])
        direct = _fe_run(store, w, "95", "-0.5", subject=w["paper2"])
        _fe_run(store, w, "99", "-0.5", subject=w["stray"])  # serves nothing
        (g,) = store.best_measure(w["fe"], serving=w["quest"])
        assert g["n"] == 2 and g["sense"] == "higher"
        assert g["best"]["id"] == direct.output_id
        assert g["best"]["value_num"] == pytest.approx(0.95)  # SI: a fraction
        assert [c["name"] for c in g["best"]["conditions"]] == [
            "product",
            "potential",
        ]
        # the sub-quest sees only what serves it
        (g2,) = store.best_measure(w["fe"], serving=w["sub"])
        assert g2["best"]["id"] == deep.output_id

    def test_direction_comes_from_the_taxon_unless_sense_is_given(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        a = _put(store, w, "u_l", "-0.30", unit="V")
        b = _put(store, w, "u_l", "-0.10", unit="V")
        (g,) = store.best_measure(w["u_l"], serving=w["quest"])
        assert g["sense"] == "lower" and g["best"]["id"] == a.output_id
        (g,) = store.best_measure(w["u_l"], serving=w["quest"], sense="max")
        assert g["best"]["id"] == b.output_id
        with pytest.raises(BadInput, match="higher/max or lower/min"):
            store.best_measure(w["u_l"], serving=w["quest"], sense="biggest")

    def test_a_taxon_without_a_direction_reports_its_rows_and_no_best(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        _put(store, w, "unranked", "3", unit="nm")
        _put(store, w, "unranked", "5", unit="nm")
        (g,) = store.best_measure(w["unranked"], serving=w["quest"])
        assert g["best"] is None and g["sense"] is None and g["n"] == 2

    def test_covers_specialises_descendants(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        _put(store, w, "cc_bond", "1.54", unit="Å")
        (g,) = store.best_measure(w["bond"], serving=w["quest"], sense="max")
        assert g["measurand"] == "C-C bond length"
        assert store.best_measure(w["cc_bond"], serving=w["quest"], sense="max")

    def test_a_she_row_without_ph_never_stands_in_for_rhe(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        """AC 5: a reference filter keeps only rows stated against it; the SHE
        row is not converted (no pH, and no convert rule is built)."""
        rhe = _put(store, w, "u_l", "-0.40", unit="V", reference="RHE")
        _put(store, w, "u_l", "-0.80", unit="V", reference="SHE")
        (g,) = store.best_measure(w["u_l"], serving=w["quest"], reference="RHE")
        assert g["reference"] == "RHE" and g["n"] == 1
        assert g["best"]["id"] == rhe.output_id
        # without the filter they are two groups, each answering for itself
        groups = store.best_measure(w["u_l"], serving=w["quest"])
        assert [(x["reference"], x["n"]) for x in groups] == [("RHE", 1), ("SHE", 1)]

    def test_a_row_missing_a_required_condition_is_flagged_and_skipped(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        """AC 6, the chemistry side: FE requires product and potential."""
        bare = _put(store, w, "fe", "99", unit="%", reference="RHE")
        full = _fe_run(store, w, "80", "-0.5")
        assert "escalation" in store.measures_for(w["paper"])[0]["meta"]
        (g,) = store.best_measure(w["fe"], serving=w["quest"])
        assert g["n"] == 1 and g["best"]["id"] == full.output_id
        assert bare.output_id != full.output_id

    def test_a_normalization_pair_is_never_compared(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        """AC 3: 3.7 per geometric area against 9.25 per ECSA are two groups."""
        conds = (_cond(w, "product", "NH3", label="product"),)
        geo = _put(
            store,
            w,
            "yield_geo",
            "3.7",
            unit="mol s⁻¹ m⁻²",
            normalization="per geometric area",
            conds=conds,
        )
        ecsa = _put(
            store,
            w,
            "yield_geo",
            "9.25",
            unit="mol s⁻¹ m⁻²",
            normalization="per ECSA",
            conds=conds,
        )
        groups = store.best_measure(w["yield_geo"], serving=w["quest"])
        assert [(g["normalization"], g["best"]["id"]) for g in groups] == [
            ("per ECSA", ecsa.output_id),
            ("per geometric area", geo.output_id),
        ]

    def test_excluded_rows(self, store: Store, w: dict[str, Any]) -> None:
        """Ambiguous, distrusted, anchor-lost, superseded, interval, bound."""
        good = _put(store, w, "u_l", "-0.10", unit="V")
        _put(store, w, "u_l", "-0.90", unit="V", measurand_status="ambiguous")
        distrusted = _put(store, w, "u_l", "-0.95", unit="V")
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE measures SET trusted = false WHERE id = %s",
                (distrusted.output_id,),
            )
        lost = _put(
            store,
            w,
            "u_l",
            "-0.97",
            unit="V",
            tier="measured",
            anchor=MeasureAnchor(w["paper"], w["chunk"], "sentence", "s0"),
        )
        with store.pool.connection() as conn:
            conn.execute(
                "DELETE FROM chunks WHERE ref_id = %s AND ord >= 0", (w["paper"],)
            )
        assert lost.output_id
        _put(store, w, "u_l", "-0.98 to -0.99", unit="V")  # an interval
        _put(store, w, "u_l", "<-0.99", unit="V")  # a bound
        old = _put(store, w, "u_l", "-0.96", unit="V")
        _put(store, w, "u_l", "-0.96", unit="V", supersedes=old.output_id)
        (g,) = store.best_measure(w["u_l"], serving=w["quest"])
        # only the good row and the superseding row remain candidates
        assert g["n"] == 2
        assert g["best"]["literal"] == "-0.96"  # lower is better
        assert good.output_id

    def test_serving_must_be_a_quest(self, store: Store, w: dict[str, Any]) -> None:
        with pytest.raises(BadInput, match="not a quest"):
            store.best_measure(w["fe"], serving=w["paper"])


class TestOrigin:
    """gr606464: the ALCHEM ``origin`` axis — where the number itself was
    produced — and its default ranking exclusion for ``ml_prediction``."""

    def test_origin_is_stored_and_shown(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        run = _put(store, w, "u_l", "-0.5", unit="V", origin="computation")
        assert store.measure_detail(run.output_id)["origin"] == "computation"
        assert "origin: computation" in h.get(id=run.output_id).body

    def test_a_bad_origin_is_refused_by_name(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        with pytest.raises(BadInput, match="origin 'guess' is not one of"):
            _put(store, w, "u_l", "-0.5", unit="V", origin="guess")

    def test_best_measure_excludes_ml_prediction_by_default(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        experimental = _put(store, w, "u_l", "-0.40", unit="V", origin="experiment")
        predicted = _put(store, w, "u_l", "-0.90", unit="V", origin="ml_prediction")
        (g,) = store.best_measure(w["u_l"], serving=w["quest"])
        # lower is better, yet the (better-scoring) prediction is left out
        assert g["n"] == 1 and g["best"]["id"] == experimental.output_id
        (g,) = store.best_measure(
            w["u_l"], serving=w["quest"], include_ml_predictions=True
        )
        assert g["n"] == 2 and g["best"]["id"] == predicted.output_id
        assert g["best"]["origin"] == "ml_prediction"

    def test_an_ml_prediction_row_stays_searchable(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        run = _put(store, w, "u_l", "-0.5", unit="V", origin="ml_prediction")
        (row,) = store.search_measures(w["u_l"]).rows
        assert row["id"] == run.output_id and row["origin"] == "ml_prediction"

    def test_put_carries_origin_and_refuses_a_bad_one(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        body = h.put(text="95", meta=TestPutRun._meta(w, origin="literature")).body
        (mid,) = [int(m) for m in re.findall(r"^mx(\d+) ", body, re.M)]
        assert store.measure_detail(mid)["origin"] == "literature"
        with pytest.raises(BadInput, match="origin 'computed' is not one of"):
            h.put(text="95", meta=TestPutRun._meta(w, origin="computed"))


class TestCensus:
    def test_counts_by_tier_reference_and_normalization(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        """AC 7's shape: how many potentials state a reference and how many do not."""
        for _ in range(3):
            _put(store, w, "u_l", "-0.1", unit="V", reference="RHE", tier="asserted")
        for _ in range(2):
            _put(store, w, "u_l", "-0.2", unit="V", tier="asserted")
        _put(store, w, "u_l", "-0.3", unit="V", reference="SHE")
        old = _put(store, w, "u_l", "-0.4", unit="V")
        _put(store, w, "u_l", "-0.5", unit="V", supersedes=old.output_id)  # live: 1
        got = store.measures_census(w["u_l"])
        assert got[0] == {
            "tier": "asserted",
            "reference": "RHE",
            "normalization": None,
            "n": 3,
        }
        by_key = {(r["tier"], r["reference"]): r["n"] for r in got}
        assert by_key == {
            ("asserted", "RHE"): 3,
            ("asserted", None): 2,
            (None, "SHE"): 1,
            (None, None): 1,
        }
        assert sum(r["n"] for r in got) == 7  # the superseded row is not counted

    def test_covers_descendants_and_inputs(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        _fe_run(store, w, "95", "-0.5")  # the potential is an input row
        (row,) = store.measures_census(w["potential"])
        assert (row["reference"], row["n"]) == ("RHE", 1)
        _put(store, w, "cc_bond", "1.5", unit="Å")
        assert sum(r["n"] for r in store.measures_census(w["bond"])) == 1


class TestSearchMeasures:
    def test_scopes_include_subject_or_anchor_and_compose(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        subject = seed_ref(store, title="Promoted material", kind="material")
        promoted = _put(
            store,
            w,
            "bond",
            "1.4",
            unit="Å",
            subject=subject,
            anchor=MeasureAnchor(w["paper"], w["chunk"], "sentence", "s0"),
        )
        direct = _put(store, w, "bond", "2", unit="Å", subject=w["paper2"])
        _put(store, w, "bond", "3", unit="Å", subject=w["stray"])
        assert {
            r["id"] for r in store.search_measures(serving_ref_id=w["quest"]).rows
        } == {promoted.output_id, direct.output_id}
        assert [
            r["id"] for r in store.search_measures(paper_ref_id=w["paper"]).rows
        ] == [promoted.output_id]
        assert [
            r["id"] for r in store.search_measures(serving_ref_id=w["sub"]).rows
        ] == [promoted.output_id]
        assert (
            store.search_measures(
                paper_ref_id=w["stray"], serving_ref_id=w["quest"]
            ).rows
            == []
        )

    def test_interval_overlap_in_si(self, store: Store, w: dict[str, Any]) -> None:
        for lit in ("0.9", "1.4", "2.1"):
            _put(store, w, "bond", lit, unit="Å")
        iv = _put(store, w, "bond", "1.8–2.2", unit="Å")
        found = store.search_measures(w["bond"], min_si=2.0e-10, max_si=2.5e-10)
        assert sorted(r["literal"] for r in found.rows) == ["1.8–2.2", "2.1"]
        assert iv.output_id in {r["id"] for r in found.rows}
        # the boundary is inclusive and survives float noise
        exact = store.search_measures(w["bond"], min_si=0.14e-9, max_si=0.14e-9)
        assert [r["literal"] for r in exact.rows] == ["1.4"]

    def test_bounds_reach_through_one_sided_rows(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        _put(store, w, "u_l", "<-0.5", unit="V")
        _put(store, w, "u_l", ">0.5", unit="V")
        low = store.search_measures(w["u_l"], max_si=-1.0)
        assert [r["literal"] for r in low.rows] == ["<-0.5"]
        high = store.search_measures(w["u_l"], min_si=1.0)
        assert [r["literal"] for r in high.rows] == [">0.5"]

    def test_text_matches_the_subject_label(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        _put(store, w, "bond", "1", unit="Å", label="Cu NWA")
        _put(store, w, "bond", "2", unit="Å", label="Pd foam")
        got = store.search_measures(w["bond"], text="cu nwa")
        assert [r["literal"] for r in got.rows] == ["1"]
        assert store.search_measures(w["bond"], text="100%").rows == []  # no wildcard

    def test_status_all_includes_the_left_out_rows(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        old = _put(store, w, "bond", "1", unit="Å")
        new = _put(store, w, "bond", "1.1", unit="Å", supersedes=old.output_id)
        _put(store, w, "bond", "5", unit="Å", measurand_status="ambiguous")
        live = store.search_measures(w["bond"])
        assert [r["id"] for r in live.rows] == [new.output_id]
        everything = store.search_measures(w["bond"], include_all=True)
        assert len(everything.rows) == 3

    def test_condition_filters_with_units(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        a = _fe_run(store, w, "95", "-0.5")
        b = _fe_run(store, w, "61", "-0.9")

        def ids(*conds: ConditionFilter) -> set[int]:
            got = store.search_measures(w["fe"], conditions=conds)
            return {r["id"] for r in got.rows}

        assert ids(ConditionFilter("potential", "<", value=-0.7)) == {b.output_id}
        assert ids(ConditionFilter("potential", "<", value=-700, unit="mV")) == {
            b.output_id
        }
        assert ids(ConditionFilter("potential", ">", value=-0.7, unit="V")) == {
            a.output_id
        }
        assert ids(ConditionFilter("potential", "=", value=-0.5)) == {a.output_id}
        assert ids(ConditionFilter("potential", "<=", value=-0.5)) == {
            a.output_id,
            b.output_id,
        }
        assert ids(ConditionFilter("product", "=", text="nh3")) == {
            a.output_id,
            b.output_id,
        }
        assert ids(ConditionFilter("product", "=", text="CO")) == set()
        assert ids(ConditionFilter("pressure", "=", value=1)) == set()
        # a unit of another kind than the input never matches
        assert ids(ConditionFilter("potential", "<", value=-0.7, unit="m")) == set()
        # both terms must hold
        assert ids(
            ConditionFilter("product", "=", text="NH3"),
            ConditionFilter("potential", "<", value=-0.7),
        ) == {b.output_id}

    def test_a_temperature_condition_reads_in_its_display_unit(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        run = _put(
            store,
            w,
            "bond",
            "1.4",
            unit="Å",
            conds=(_cond(w, "temperature", "25", unit="°C"),),
        )
        stored = store.measures_for(w["paper"])
        temp = [r for r in stored if r["direction"] == "input"][0]
        assert temp["value_num"] == pytest.approx(298.15)  # SI: kelvin

        def hit(**kw: Any) -> bool:
            f = ConditionFilter("temperature", **kw)
            return bool(store.search_measures(w["bond"], conditions=[f]).rows)

        assert hit(op="=", value=25.0)  # bare number: the display unit, °C
        assert hit(op=">", value=20, unit="°C")
        assert hit(op="<", value=300, unit="K")
        assert not hit(op=">", value=300, unit="K")
        assert run.output_id


# ── the non-chemistry round trip ───────────────────────────────────────────


class TestLlmRoundTrip:
    @pytest.fixture
    def llm(self, store: Store, w: dict[str, Any]) -> dict[str, Any]:
        """decode tokens/s on an ``llm`` subject: pint cannot parse ``tok``, so
        the canonical unit is 1/s and there is no display unit."""
        d: dict[str, Any] = {}
        d["model"] = store.insert_ref(kind="llm", slug=None, title="Qwen-Next 80B").id
        d["decode"] = _taxon(
            store, "decode throughput", unit="1/s", higher=True, parent=w["start"]
        )
        d["quant"] = _taxon(store, "quantisation", parent=w["start"])
        d["hardware"] = _taxon(store, "hardware", parent=w["start"])
        w.update(d)
        for q, hw, tps in (("Q4", "M2-Ultra", "38.5"), ("Q8", "M2-Ultra", "22.1")):
            _put(
                store,
                w,
                "decode",
                tps,
                unit="1/s",
                subject=d["model"],
                label="Qwen-Next 80B",
                tier="asserted",
                conds=(
                    MeasureSpec(
                        d["quant"],
                        q,
                        d["model"],
                        value_text=q,
                        meta={"condition": "quant"},
                    ),
                    MeasureSpec(d["hardware"], hw, d["model"], value_text=hw),
                ),
            )
        return d

    def test_search_by_condition_finds_it(
        self, store: Store, w: dict[str, Any], llm: dict[str, Any]
    ) -> None:
        h = MeasureHandler(hub=Hub(store=store))
        out = h.search(q="quant=Q4").body
        assert "38.5 1/s" in out and "22.1" not in out
        assert "quant=Q4" in out and "hardware=M2-Ultra" in out
        assert "asserted" in out and "Qwen-Next 80B" in out
        out = h.search(
            property="measurand/decode-throughput", q='hardware="M2 Ultra"'
        ).body
        assert "38.5 1/s" in out and "22.1 1/s" in out
        none = h.search(property="measurand/decode-throughput", q="quant=Q2").body
        assert none.startswith("no measures match")

    def test_best_over_a_quest_the_model_serves(
        self, store: Store, w: dict[str, Any], llm: dict[str, Any]
    ) -> None:
        store.add_link(
            src_ref_id=llm["model"], dst_ref_id=w["quest"], relation="serves"
        )
        (g,) = store.best_measure(llm["decode"], serving=w["quest"])
        assert g["best"]["literal"] == "38.5"


# ── the handler ────────────────────────────────────────────────────────────


@pytest.fixture
def h(store: Store) -> MeasureHandler:
    return MeasureHandler(hub=Hub(store=store))


class TestSearchHandler:
    def test_scope_only_and_composed_search(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        wanted = _put(store, w, "bond", "1.4", unit="Å")
        _put(store, w, "bond", "0.9", unit="Å")
        _put(store, w, "bond", "2", unit="Å", subject=w["stray"])
        _put(store, w, "u_l", "2", unit="V")
        for paper in (w["paper"], str(w["paper"]), f"pa{w['paper']}"):
            assert h.search(args={"paper": paper}).body.startswith("# 3 measure(s)")
        assert h.search(args={"serves": f"quest:{w['quest']}"}).body.startswith(
            "# 3 measure(s)"
        )
        unrelated = store.insert_ref(kind="quest", slug=None, title="Unrelated")
        assert h.search(args={"serves": f"quest:{unrelated.id}"}).body.startswith(
            "no measures match"
        )
        out = h.search(
            property=str(w["bond"]),
            min=1,
            q="Cu NWA",
            args={"paper": w["paper"], "serves": f"quest:{w['quest']}"},
        ).body
        assert out.startswith("# 1 measure(s)") and f"mx{wanted.output_id} " in out

    def test_paper_scope_resolves_cite_key_slug(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        paper = store.insert_ref(
            kind="paper", slug="smith2020x", title="Cite-key paper"
        )
        wanted = _put(store, w, "bond", "1.4", unit="Å", subject=paper.id)
        _put(store, w, "bond", "2.1", unit="Å")
        out = h.search(args={"paper": "smith2020x"}).body
        assert out.startswith("# 1 measure(s)")
        assert f"mx{wanted.output_id} " in out

    @pytest.mark.parametrize("key", ["paper", "serves"])
    def test_invalid_scope_never_widens_search(
        self, store: Store, w: dict[str, Any], h: MeasureHandler, key: str
    ) -> None:
        _put(store, w, "bond", "1.4", unit="Å")
        wrong_kind = f"quest:{w['quest']}" if key == "paper" else f"pa{w['paper']}"
        for value in (wrong_kind, "nonsense"):
            with pytest.raises((BadInput, NotFound)):
                h.search(property=str(w["bond"]), args={key: value})

    def test_range_search_with_unit_and_default_display_unit(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        for lit in ("0.9", "1.4", "2.1"):
            _put(store, w, "bond", lit, unit="Å")
        out = h.search(
            property="measurand/bond-length", min=1.0, max=1.5, unit="Å"
        ).body
        assert out.startswith("# 1 measure(s)")
        assert "1.4 Å" in out and "2.1" not in out and "0.9 Å" not in out
        # no unit=: bounds read in the taxon's display unit (Å)
        same = h.search(property="measurand/bond-length", min=1.0, max=1.5).body
        assert same.splitlines()[1:] == out.splitlines()[1:]
        # another unit: bounds and output both follow it
        nm = h.search(
            property="measurand/bond-length", min=0.1, max=0.15, unit="nm"
        ).body
        assert "0.14 nm" in nm and "1.4 Å" not in nm
        # the output never reads 0.00000000014 m
        assert "e-10" not in out and "0.0000" not in out

    def test_unitless_fraction_on_a_canonical_less_measurand_scales(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        # gr728612: apparent-quantum-efficiency shape — a fraction measurand
        # with no canonical unit but display '%'. The stored number is the
        # fraction: the display scales it (0.001 -> '0.1 %', never an
        # unscaled '0.001 %') and a range bound in '%' converts to the
        # stored fraction.
        aqe = _taxon(
            store, "Apparent quantum efficiency", display="%", parent=w["start"]
        )
        run = store.insert_measure(
            MeasureSpec(
                measurand_ref_id=aqe,
                literal="0.001",
                subject_ref_id=w["paper"],
                reported_unit=None,
                subject="PhotoCathode",
            ),
            [],
            actor="reader",
            model="m1",
        )
        body = h.get(id=run.output_id).body
        assert "value: 0.1 %   SI: 0.001" in body
        out = h.search(property=str(aqe), min=0.05, unit="%").body
        assert f"mx{run.output_id} " in out and "0.1 %" in out
        # no unit=: the bound reads in the taxon's display unit, same result
        same = h.search(property=str(aqe), min=0.05).body
        assert f"mx{run.output_id} " in same
        # a bound above the value in '%' leaves it out
        assert h.search(property=str(aqe), min=1, unit="%").body.startswith(
            "no measures match"
        )
        # a unit that does not scale a unitless number is refused
        with pytest.raises(BadInput, match="no canonical unit"):
            h.search(property=str(aqe), min=1, unit="m")

    @pytest.mark.parametrize("unit", ["g/mol", "mol/g"])
    def test_a_molar_mass_unit_on_a_canonical_less_measurand_refuses_cleanly(
        self,
        store: Store,
        w: dict[str, Any],
        h: MeasureHandler,
        unit: str,
    ) -> None:
        # gr728612 review: g/mol against dimensionless takes the molar-mass
        # bridge and raised NeedsMolarMass, escaping search unhandled; the
        # no-canonical-unit BadInput must catch it like any other mismatch.
        aqe = _taxon(
            store, "Apparent quantum efficiency", display="%", parent=w["start"]
        )
        with pytest.raises(BadInput, match="no canonical unit"):
            h.search(property=str(aqe), min=1, unit=unit)
        # the same unit as the taxon's own display unit (no unit= given)
        other = _taxon(store, "Molar mass disguised", display=unit, parent=w["start"])
        with pytest.raises(BadInput, match="no canonical unit"):
            h.search(property=str(other), min=1)

    def test_property_resolves_like_taxon_addresses(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        _put(store, w, "cc_bond", "1.54", unit="Å")
        for prop in (
            f"tn{w['bond']}",
            f"taxon:{w['bond']}",
            str(w["bond"]),
            "bond length",
        ):
            assert "1.54 Å" in h.search(property=prop).body, prop

    def test_a_bound_needs_a_property_and_a_matching_unit(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        with pytest.raises(BadInput, match="need property"):
            h.search(min=1.0)
        with pytest.raises(BadInput, match="needs property=, or q="):
            h.search()
        with pytest.raises(BadInput, match="above max"):
            h.search(property=str(w["bond"]), min=2.0, max=1.0)
        with pytest.raises(BadInput):
            h.search(property=str(w["bond"]), min=1.0, unit="V")
        with pytest.raises(BadInput, match="status"):
            h.search(property=str(w["bond"]), status="bogus")

    def test_status_all_marks_left_out_rows(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        old = _put(store, w, "bond", "1", unit="Å")
        _put(store, w, "bond", "1.1", unit="Å", supersedes=old.output_id)
        _put(store, w, "bond", "9", unit="Å", measurand_status="ambiguous")
        live = h.search(property=str(w["bond"])).body
        assert "1.1 Å" in live and "9 Å" not in live and "superseded" not in live
        both = h.search(property=str(w["bond"]), status="all").body
        assert "superseded by" in both and "ambiguous measurand" in both
        assert both.startswith("# 3 measure(s)")

    def test_lines_carry_subject_value_conditions_tier_and_paper(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        _fe_run(store, w, "95", "-0.5")
        out = h.search(property="measurand/faradaic-efficiency", min=90, unit="%").body
        line = out.splitlines()[1]
        assert line.startswith("mx")
        assert "Cu NWA" in line and "Faradaic efficiency: 95 %" in line
        assert "product=NH3" in line and "potential=-0.5 V vs RHE" in line
        assert "tier unknown" in line
        assert line.endswith("—")  # no anchor: no source paper handle
        assert "vs RHE" in line

    def test_pagination(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        for i in range(5):
            _put(store, w, "bond", f"1.{i}", unit="Å")
        out = h.search(property=str(w["bond"]), page_size=2).body
        assert len(out.splitlines()) == 4 and "3 more: page=2" in out
        assert (
            len(
                h.search(property=str(w["bond"]), page_size=2, page=3).body.splitlines()
            )
            == 2
        )

    def test_interval_and_bound_values_render(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        _put(store, w, "bond", "1.8–2.2", unit="Å")
        _put(store, w, "bond", "<3", unit="Å")
        _put(store, w, "bond", "9.6 ± 1.7", unit="Å")
        _put(store, w, "bond", "Cordierite")
        out = h.search(property=str(w["bond"])).body
        assert "1.8–2.2 Å" in out and "< 3 Å" in out and "9.6 ± 1.7 Å" in out
        assert "Cordierite" in out

    def test_inclusive_bound_literals_render_an_inclusive_sign(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        # gr716878: 'by 350 K' is an inclusive ceiling — the measures view
        # must not turn the endpoint strict.
        _put(
            store,
            w,
            "temperature",
            "by 350",
            unit="K",
            value_num=350,
            value_form="upper_bound",
        )
        _put(store, w, "temperature", "≤573", unit="K")
        _put(
            store,
            w,
            "temperature",
            "at most 0.2",
            unit="K",
            value_num=0.2,
            value_form="upper_bound",
        )
        out = h.search(property=str(w["temperature"]), unit="K").body
        assert "≤ 350 K" in out and "≤ 573 K" in out and "≤ 0.2 K" in out

    def test_strict_bound_literals_keep_the_strict_sign(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        _put(store, w, "temperature", "<3", unit="K")
        _put(
            store,
            w,
            "temperature",
            "less than 5",
            unit="K",
            value_num=5,
            value_form="upper_bound",
        )
        _put(
            store,
            w,
            "temperature",
            "more than 1",
            unit="K",
            value_num=1,
            value_form="lower_bound",
        )
        _put(
            store,
            w,
            "temperature",
            "1.4",
            unit="K",
            value_low=1.4,
            value_form="lower_bound",
        )
        out = h.search(property=str(w["temperature"]), unit="K").body
        assert "< 3 K" in out and "< 5 K" in out and "> 1 K" in out
        # a bare-number literal carries no evidence either way: the
        # long-standing strict rendering stands
        assert "> 1.4 K" in out


class TestDispatchSurface:
    @pytest.fixture
    def mounted(self, runtime_with_store: Any) -> Any:
        from precis.tools import core

        core._runtime = runtime_with_store
        try:
            yield core
        finally:
            core._runtime = None

    @staticmethod
    def _text(out: Any) -> str:
        content = getattr(out, "content", None)
        return content[0].text if content else str(out)

    def test_unit_is_a_declared_search_param(self) -> None:
        import inspect

        from precis.tools import core

        assert "unit" in inspect.signature(core.search).parameters
        assert "`unit=`" in (core.search.__doc__ or "")

    def test_scope_args_through_the_verb(
        self, store: Store, w: dict[str, Any], mounted: Any
    ) -> None:
        run = _put(store, w, "bond", "1.4", unit="Å")
        out = self._text(
            mounted.search(
                kind="measure",
                args={"paper": f"pa{w['paper']}", "serves": f"quest:{w['quest']}"},
            )
        )
        assert f"mx{run.output_id} " in out and "error" not in out.lower()

    def test_search_through_the_verb(
        self, store: Store, w: dict[str, Any], mounted: Any
    ) -> None:
        _put(store, w, "bond", "1.4", unit="Å")
        out = self._text(
            mounted.search(
                kind="measure",
                property="measurand/bond-length",
                min=1.0,
                max=1.5,
                unit="Å",
            )
        )
        assert "1.4 Å" in out and "error" not in out.lower()

    def test_other_kinds_refuse_unit_and_measure_refuses_unknown_facets(
        self, store: Store, w: dict[str, Any], mounted: Any
    ) -> None:
        out = self._text(mounted.search(kind="memory", q="x", unit="Å"))
        assert "error" in out.lower() and "unit" in out
        out = self._text(
            mounted.search(
                kind="measure", property="measurand/bond-length", maturity="lab"
            )
        )
        assert "error" in out.lower() and "maturity" in out

    def test_get_by_id_and_by_handle(
        self, store: Store, w: dict[str, Any], mounted: Any
    ) -> None:
        run = _put(store, w, "bond", "1.4", unit="Å")
        for ident in (run.output_id, str(run.output_id), f"mx{run.output_id}"):
            out = self._text(mounted.get(kind="measure", id=ident))
            assert f"# mx{run.output_id}" in out and "literal: 1.4" in out, ident
        out = self._text(mounted.get(kind="measure", id=f"mx{run.output_id}"))
        assert "1.4 Å" in out
        # mx<N> addresses a measures row, not a ref (td707074): the bare
        # handle does not self-identify, so kind='measure' is required.
        assert "missing kind=" in self._text(mounted.get(id=f"mx{run.output_id}"))

    def test_fisheye_is_unsupported_with_a_reason(
        self, store: Store, w: dict[str, Any], mounted: Any
    ) -> None:
        run = _put(store, w, "bond", "1.4", unit="Å")
        out = self._text(mounted.get(kind="measure", id=run.output_id, view="fisheye"))
        assert "Unsupported" in out and "not a node" in out
        with pytest.raises(Unsupported, match="not a node"):
            MeasureHandler(hub=Hub(store=store)).get(
                id=run.output_id, view="fisheye+1hop"
            )
        with pytest.raises(Unsupported):
            MeasureHandler(hub=Hub(store=store)).get(
                id=run.output_id, view="kwd+recall"
            )

    def test_fisheye_totality_over_the_registry(self) -> None:
        """Every registered handler either has the ladder or says why not."""
        assert MeasureHandler.spec.is_numeric and MeasureHandler.spec.kind == "measure"

    def test_put_run_through_slim_args_reason_and_items(
        self, store: Store, w: dict[str, Any], mounted: Any
    ) -> None:
        """gr716949: the slim schema hides ``items=``/``reason=`` (they are
        not CORE_PARAMS), so the skills document them inside ``args=``.
        That spelling must write the full run: ``args['items']`` promotes to
        the handler's top-level ``items=`` and ``args['reason']`` hoists to
        the revision context — silently dropping the input rows would leave
        every condition unrecorded."""
        from precis.tools.mcp_slim import make_slim_verb

        verb = make_slim_verb("put", mounted.put)
        out = self._text(
            verb(
                kind="measure",
                text="95",
                meta=TestPutRun._meta(w),
                args={
                    "reason": "read-paper pa1",
                    "items": TestPutRun._items(),
                },
            )
        )
        assert "[error:" not in out, out
        assert "deprecated" not in out
        ids = [int(m) for m in re.findall(r"^mx(\d+) ", out, re.M)]
        assert len(ids) == 3, out
        rows = [store.measure_detail(i) for i in ids]
        assert {r["direction"] for r in rows} == {"output", "input"}

    def test_put_run_through_slim_top_level_items_is_deprecated_but_works(
        self, store: Store, w: dict[str, Any], mounted: Any
    ) -> None:
        """The pre-slim top-level spelling still lands (folded into ``args=``
        with a deprecation note) so legacy callers do not silently no-op."""
        from precis.tools.mcp_slim import make_slim_verb

        verb = make_slim_verb("put", mounted.put)
        out = self._text(
            verb(
                kind="measure",
                text="95",
                meta=TestPutRun._meta(w),
                items=TestPutRun._items(),
                reason="read-paper pa1",
            )
        )
        assert "[error:" not in out, out
        assert "deprecated" in out
        ids = [int(m) for m in re.findall(r"^mx(\d+) ", out, re.M)]
        assert len(ids) == 3, out

    def test_put_run_full_verb_args_reason_and_items(
        self, store: Store, w: dict[str, Any], mounted: Any
    ) -> None:
        """The full (non-slim) verb has no promotion layer: the documented
        ``args={'reason':…, 'items':[…]}`` spelling must still write the
        input rows, not drop them silently."""
        out = self._text(
            mounted.put(
                kind="measure",
                text="95",
                meta=TestPutRun._meta(w),
                args={
                    "reason": "read-paper pa1",
                    "items": TestPutRun._items(),
                },
            )
        )
        assert "[error:" not in out, out
        ids = [int(m) for m in re.findall(r"^mx(\d+) ", out, re.M)]
        assert len(ids) == 3, out

    def test_review_through_slim_args_spelling(
        self, store: Store, w: dict[str, Any], mounted: Any
    ) -> None:
        """td730858 moved the review spelling into ``args=`` too; pin it."""
        from precis.tools.mcp_slim import make_slim_verb

        run = _put(
            store,
            w,
            "fe",
            "95",
            unit="%",
            reference="RHE",
            tier="measured",
            source_attribution="own_work",
            anchor=MeasureAnchor(w["paper"], w["chunk"], "sentence", "s0"),
            conds=(
                _cond(w, "product", "NH3", label="product"),
                _cond(w, "potential", "-0.5", unit="V", ref="RHE"),
            ),
        )
        verb = make_slim_verb("edit", mounted.edit)
        out = self._text(
            verb(
                kind="measure",
                id=f"mx{run.output_id}",
                text="95 is printed in the anchor sentence",
                args={
                    "review": "model",
                    "verdict": "approved",
                    "meta": {"model": "claude-opus-5-5"},
                },
            )
        )
        assert "[error:" not in out, out
        assert "approved" in out


class TestGetRow:
    def _measured(self, store: Store, w: dict[str, Any]) -> Any:
        return _put(
            store,
            w,
            "fe",
            "95",
            unit="%",
            reference="RHE",
            tier="measured",
            source_attribution="own_work",
            anchor=MeasureAnchor(w["paper"], w["chunk"], "sentence", "s0"),
            conds=(
                _cond(w, "product", "NH3", label="product"),
                _cond(w, "potential", "-0.5", unit="V", ref="RHE"),
            ),
        )

    def test_table_cell_and_transform_under_the_anchor(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        run = _put(
            store,
            w,
            "bond",
            "1.4",
            unit="Å",
            anchor=MeasureAnchor(w["paper"], w["chunk"], "sentence", "s0"),
            meta={
                "table": {
                    "chunk": w["chunk"],
                    "table": 2,
                    "row": 1,
                    "col": 4,
                    "header": "Saturation sticking s_rev",
                },
                "transform": "log10",
                "printed_value": 13,
            },
        )
        out = h.get(id=run.output_id).body
        table = f'table: T2 · pc{w["chunk"]} row 1 col 4 "Saturation sticking s_rev"'
        assert table in out
        assert "transform: log10 (printed 13)" in out
        assert out.index("anchor:") < out.index(table) < out.index("transform:")

    @pytest.mark.parametrize(
        ("extra_meta", "expected"),
        [
            pytest.param({}, "transform: log10", id="missing-printed-value"),
            pytest.param(
                {"printed_value": None}, "transform: log10", id="null-printed-value"
            ),
            pytest.param(
                {"printed_value": 0},
                "transform: log10 (printed 0)",
                id="zero-printed-value",
            ),
        ],
    )
    def test_transform_printed_value_is_optional(
        self,
        store: Store,
        w: dict[str, Any],
        h: MeasureHandler,
        extra_meta: dict[str, Any],
        expected: str,
    ) -> None:
        run = _put(
            store,
            w,
            "bond",
            "1.4",
            unit="Å",
            anchor=MeasureAnchor(w["paper"], w["chunk"], "sentence", "s0"),
            meta={"transform": "log10", **extra_meta},
        )
        lines = h.get(id=run.output_id).body.splitlines()
        assert [line for line in lines if line.startswith("transform:")] == [expected]

    def test_unanchored_row_keeps_no_anchor_rendering(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        run = _put(store, w, "bond", "1.4", unit="Å")
        out = h.get(id=run.output_id).body
        assert "anchor: none" in out
        assert "table:" not in out and "transform:" not in out

    def test_renders_everything_a_review_needs(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        run = self._measured(store, w)
        out = h.get(id=run.output_id).body
        assert "literal: 95 (reported unit: %)" in out
        assert "value: 95 %   SI: 0.95" in out
        assert (
            f"measurand: tn{w['fe']} Faradaic efficiency (measurand/faradaic-efficiency)"
            in out
        )
        assert f"subject: pa{w['paper']} Deep paper" in out
        assert "subject label: Cu NWA" in out and f"run: {run.run_key}" in out
        assert "  - product=NH3" in out and "potential=-0.5 V vs RHE" in out
        assert "tier: measured · origin: — · attribution: own_work" in out
        assert "extraction: anchor_matched" in out
        assert (
            f"anchor: pa{w['paper']} Deep paper · pc{w['chunk']} · sentence: s0" in out
        )
        assert "reviews:\n  (none)" in out and "supersession: none" in out
        assert "written: " in out and out.count("Z") >= 1

    def test_a_current_and_a_stale_review(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        run = self._measured(store, w)
        store.record_target_review(
            "measure", run.output_id, actor="alice", verdict="approved"
        )
        store.record_target_review(
            "measure",
            run.output_id,
            actor="checker",
            model="big-model",
            version="v2",
            verdict="rejected",
            note="wrong column",
        )
        out = h.get(id=run.output_id).body
        assert (
            "approved by alice, version 0" in out
            and "current" in out
            and "STALE" not in out
        )
        assert (
            "rejected by checker / big-model, version v2" in out
            and "— wrong column" in out
        )
        # deleting the anchoring chunk changes the frozen anchor link: every review goes stale
        with store.pool.connection() as conn:
            conn.execute(
                "DELETE FROM chunks WHERE ref_id = %s AND ord >= 0", (w["paper"],)
            )
        out = h.get(id=run.output_id).body
        assert out.count("STALE") == 2 and "current" not in out.split("reviews:")[1]
        assert "anchor: LOST" in out and "flags: anchor lost" in out

    def test_a_bound_stored_in_low_or_high_still_shows_its_sign(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        # pilot corrections mx373/mx376 carried the bound in value_low and
        # printed as a bare number on get and the quest view.
        run = _put(
            store,
            w,
            "bond",
            "1.4",
            unit="Å",
            value_low=1.4,
            value_form="lower_bound",
        )
        out = h.get(id=run.output_id).body
        assert "value: > 1.4 Å" in out and "SI: > 1.4e-10 m" in out

    def test_an_inclusive_bound_shows_its_sign_on_get(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        run = _put(
            store,
            w,
            "temperature",
            "by 350",
            unit="K",
            value_num=350,
            value_form="upper_bound",
        )
        out = h.get(id=run.output_id).body
        # the SI line shows the stored (canonical) reading: the inclusive
        # endpoint survives conversion, not just the display-unit line
        assert "SI: ≤ 350 K" in out

    def test_the_si_line_keeps_bounds_intervals_and_error(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        iv = _put(store, w, "bond", "1.8–2.2", unit="Å")
        assert "SI: 1.8e-10–2.2e-10 m" in h.get(id=iv.output_id).body
        er = _put(store, w, "bond", "9.6 ± 1.7", unit="Å")
        assert "SI: 9.6e-10 ± 1.7e-10 m" in h.get(id=er.output_id).body

    def test_one_current_one_stale_on_the_same_row(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        run = self._measured(store, w)
        store.record_target_review(
            "measure", run.output_id, actor="old", verdict="approved"
        )
        with store.pool.connection() as conn:
            conn.execute(
                "DELETE FROM chunks WHERE ref_id = %s AND ord >= 0", (w["paper"],)
            )
        store.record_target_review(
            "measure", run.output_id, actor="new", verdict="approved"
        )
        out = h.get(id=run.output_id).body
        assert (
            "approved by new, version 0" in out and "approved by old, version 0" in out
        )
        lines = {
            ln.split(" by ")[1].split(",")[0]: ln
            for ln in out.splitlines()
            if "version 0" in ln
        }
        assert lines["new"].rstrip().endswith("current")
        assert "STALE" in lines["old"]

    def test_the_supersession_chain(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        a = _put(store, w, "bond", "1.4", unit="Å")
        b = _put(store, w, "bond", "1.5", unit="Å", supersedes=a.output_id)
        c = _put(store, w, "bond", "1.6", unit="Å", supersedes=b.output_id)
        out = h.get(id=b.output_id).body
        assert (
            f"supersession: {a.output_id} (superseded) -> [{b.output_id}] (superseded)"
            f" -> {c.output_id}" in out
        )
        assert "flags: superseded by" in out

    def test_missing_and_malformed_ids(self, store: Store, h: MeasureHandler) -> None:
        from precis.errors import NotFound

        with pytest.raises(NotFound, match="measure 999999 not found"):
            h.get(id=999999)
        with pytest.raises(BadInput, match="integer or an mx handle"):
            h.get(id="abc")
        with pytest.raises(BadInput, match="needs id"):
            h.get()
        with pytest.raises(BadInput, match="no view"):
            h.get(id=1, view="bogus")

    def test_escalation_is_shown(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        run = _put(store, w, "fe", "99", unit="%")
        out = h.get(id=run.output_id).body
        assert "flags: escalated: required_condition_missing" in out
        assert "escalation: {'rule': 'required_condition_missing'" in out


# ── the quest view ─────────────────────────────────────────────────────────


class TestQuestMeasuresView:
    def _view(self, store: Store, quest: int) -> str:
        return QuestHandler(hub=Hub(store=store)).get(id=quest, view="measures").body

    @pytest.mark.parametrize("verdict", [None, "proposed", "approved"])
    def test_view_reports_current_review_state_and_excludes_rejected_winner(
        self, store: Store, w: dict[str, Any], verdict: str | None
    ) -> None:
        fallback = _fe_run(store, w, "80", "-0.5")
        rejected = _fe_run(store, w, "95", "-0.5")
        store.record_target_review(
            "measure", rejected.output_id, actor="checker", verdict="rejected"
        )
        if verdict is not None:
            store.record_target_review(
                "measure", fallback.output_id, actor="checker", verdict=verdict
            )
        out = self._view(store, w["quest"])
        assert f"mx{fallback.output_id}" in out and "80 %" in out
        assert f"mx{rejected.output_id}" not in out and "95 %" not in out
        assert f"review={verdict or 'unreviewed'}" in out
        assert "higher is better, n=1" in out

    def test_all_rejected_rows_leave_no_group(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        run = _fe_run(store, w, "95", "-0.5")
        store.record_target_review(
            "measure", run.output_id, actor="checker", verdict="rejected"
        )
        out = self._view(store, w["quest"])
        assert "no live measures" in out
        assert "rejected by their newest current review" in out

    def test_best_per_group_over_everything_serving(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        """AC 8: the quest table is a plain select over measures."""
        _fe_run(store, w, "61", "-0.9", subject=w["paper"])
        best = _fe_run(store, w, "95", "-0.5", subject=w["paper2"])
        _fe_run(store, w, "99", "-0.5", subject=w["stray"])
        _put(store, w, "u_l", "-0.30", unit="V", reference="RHE")
        _put(store, w, "u_l", "-0.80", unit="V", reference="SHE")
        _put(store, w, "unranked", "3", unit="nm")
        out = self._view(store, w["quest"])
        lines = out.splitlines()
        assert lines[0].startswith(f"# measures — quest {w['quest']}: NO to N")
        fe = [ln for ln in lines if ln.startswith("Faradaic efficiency")]
        assert len(fe) == 1
        assert "95 %" in fe[0] and "99 %" not in fe[0] and "61 %" not in fe[0]
        assert f"mx{best.output_id}" in fe[0]
        assert "product=NH3" in fe[0] and "potential=-0.5 V vs RHE" in fe[0]
        assert "higher is better, n=2" in fe[0]
        # two references are two lines, never compared
        ul = [ln for ln in lines if ln.startswith("limiting potential")]
        assert len(ul) == 2
        assert any("vs RHE: -0.3 V" in ln for ln in ul)
        assert any("vs SHE: -0.8 V" in ln for ln in ul)
        # a measurand with no direction says so
        assert any(ln.startswith("particle size: 1 row(s), no best") for ln in lines)

    def test_the_group_label_names_the_categorical_partition(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        _fe_run(store, w, "61", "-0.9")
        _put(
            store,
            w,
            "fe",
            "98",
            unit="%",
            conds=(
                _cond(w, "product", "NO2", label="product"),
                _cond(w, "potential", "-0.5", unit="V", ref="RHE"),
            ),
            reference="RHE",
        )
        out = self._view(store, w["quest"])
        assert "Faradaic efficiency vs RHE · product=NH3: 61 %" in out
        assert "Faradaic efficiency vs RHE · product=NO2: 98 %" in out

    def test_a_quest_with_nothing_says_so(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        assert "no live measures" in self._view(store, w["quest"])

    def test_view_is_listed_among_the_quest_views(
        self, store: Store, w: dict[str, Any]
    ) -> None:
        with pytest.raises(Unsupported) as ei:
            QuestHandler(hub=Hub(store=store)).get(id=w["quest"], view="deeds")
        assert "measures" in str(ei.value) or "measures" in " ".join(
            getattr(ei.value, "options", []) or []
        )


# ── Build C: the write verbs ───────────────────────────────────────────────


class TestPutRun:
    @staticmethod
    def _meta(w: dict[str, Any], **over: Any) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "measurand": "measurand/faradaic-efficiency",
            "subject": f"pa{w['paper']}",
            "subject_label": "Cu NWA",
            "subject_group": "fi1",
            "reported_unit": "%",
            "reference": "RHE",
            "tier": "measured",
            "anchor": {
                "chunk": f"pc{w['chunk']}",
                "anchor_scheme": "sentence",
                "span": "s0",
            },
        }
        meta.update(over)
        return meta

    @staticmethod
    def _items() -> list[dict[str, Any]]:
        return [
            {
                "measurand": "measurand/potential",
                "literal": "-0.5",
                "reported_unit": "V",
                "reference": "RHE",
            },
            {
                "measurand": "measurand/reaction-product",
                "text": "NH3",
                "condition": "product",
            },
        ]

    def test_round_trip_output_and_two_inputs(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        body = h.put(text="95", meta=self._meta(w), items=self._items()).body
        ids = [int(m) for m in re.findall(r"^mx(\d+) ", body, re.M)]
        assert len(ids) == 3, body
        assert body.splitlines()[0].startswith("run run:")
        rows = [store.measure_detail(i) for i in ids]
        assert len({r["run_key"] for r in rows}) == 1
        out, pot, prod = rows
        assert (out["direction"], pot["direction"], prod["direction"]) == (
            "output",
            "input",
            "input",
        )
        assert out["value_num"] == pytest.approx(0.95)
        assert pot["value_num"] == pytest.approx(-0.5)
        assert (out["subject"], out["subject_group"]) == ("Cu NWA", "fi1")
        assert pot["subject_group"] == "fi1"  # inherited from the output
        assert prod["literal"] == "NH3" and prod["meta"]["condition"] == "product"
        assert out["extraction_status"] == "anchor_matched"
        assert out["anchor"]["chunk_id"] == w["chunk"]
        assert out["actor"] == "agent"
        # the required conditions were met by the inputs: no escalation flag
        assert "escalation" not in (out["meta"] or {})
        # the product 'NH3' is not in the chunk: the inherited anchor flags it
        assert f"mx{prod['id']} anchor_mismatch" in body and "flagged:" in body

    def test_an_explicit_run_key_and_model_are_kept(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        body = h.put(text="95", meta=self._meta(w, run_key="fi1#1", model="mid-1")).body
        assert body.startswith("run fi1#1:")
        (mid,) = [int(m) for m in re.findall(r"^mx(\d+) ", body, re.M)]
        assert store.measure_detail(mid)["model"] == "mid-1"

    def test_missing_required_condition_is_flagged_in_the_answer(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        body = h.put(text="95", meta=self._meta(w)).body
        assert "escalation required_condition_missing" in body
        assert "condition=potential" in body

    def test_a_missing_measurand_is_refused_naming_the_field(
        self, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        meta = self._meta(w)
        del meta["measurand"]
        with pytest.raises(BadInput, match=r"meta\.measurand") as ei:
            h.put(text="95", meta=meta)
        assert 'create {"path": "measure/put"' in (ei.value.next or "")

    def test_an_input_error_names_its_index(
        self, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        with pytest.raises(BadInput, match=r"items\[1\]\.measurand"):
            h.put(
                text="95",
                meta=self._meta(w),
                items=[
                    {"measurand": "measurand/potential", "literal": "-0.5"},
                    {"literal": "NH3"},
                ],
            )
        with pytest.raises(BadInput, match=r"items\[0\]: unknown field"):
            h.put(
                text="95",
                meta=self._meta(w),
                items=[{"measurand": "measurand/potential", "literal": "1", "x": 1}],
            )

    def test_other_field_errors_are_named(
        self, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        with pytest.raises(BadInput, match=r"meta\.value_num"):
            h.put(text="95", meta=self._meta(w, value_num="x"))
        with pytest.raises(BadInput, match=r"meta\.subject"):
            h.put(text="95", meta=self._meta(w, subject="nonsense"))
        with pytest.raises(BadInput, match=r"meta\.anchor\.chunk"):
            h.put(
                text="95",
                meta=self._meta(
                    w, anchor={"chunk": "zz9", "anchor_scheme": "x", "span": "s"}
                ),
            )
        with pytest.raises(BadInput, match="unknown field"):
            h.put(text="95", meta=self._meta(w, bogus=1))
        with pytest.raises(BadInput, match="literal"):
            h.put(text="  ", meta=self._meta(w))
        with pytest.raises(BadInput, match="append-only"):
            h.put(text="95", meta=self._meta(w), id=3)

    def test_an_unknown_anchor_scheme_is_refused_naming_the_field(
        self, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        """gr728422: 'list' used to pass and stamp anchor_matched on the
        whole chunk; the scheme is refused by name now."""
        with pytest.raises(BadInput, match=r"meta\.anchor\.anchor_scheme"):
            h.put(
                text="95",
                meta=self._meta(
                    w,
                    anchor={
                        "chunk": f"pc{w['chunk']}",
                        "anchor_scheme": "list",
                        "span": "x",
                    },
                ),
            )

    def test_an_unreadable_anchor_span_is_refused_naming_the_field(
        self, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        with pytest.raises(BadInput, match=r"meta\.anchor\.span"):
            h.put(
                text="95",
                meta=self._meta(
                    w,
                    anchor={
                        "chunk": f"pc{w['chunk']}",
                        "anchor_scheme": "sentence",
                        "span": "x",
                    },
                ),
            )

    def test_measured_without_an_anchor_is_refused(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        meta = self._meta(w)
        del meta["anchor"]
        with pytest.raises(BadInput, match="anchored primary edge"):
            h.put(text="95", meta=meta)
        # a refusal wrote nothing
        assert store.search_measures(w["fe"], include_all=True).rows == []

    def test_a_note_on_the_output_and_an_item_is_stored_and_shown(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        items = self._items()
        items[0]["note"] = "  read off Fig 2b  "
        body = h.put(
            text="95", meta=self._meta(w, note="averaged over 3 cells"), items=items
        ).body
        ids = [int(m) for m in re.findall(r"^mx(\d+) ", body, re.M)]
        out, pot, prod = (store.measure_detail(i) for i in ids)
        assert out["meta"]["note"] == "averaged over 3 cells"
        assert pot["meta"]["note"] == "read off Fig 2b"
        assert "note" not in (prod["meta"] or {})
        assert "note: averaged over 3 cells" in h.get(id=out["id"]).body
        assert "note: read off Fig 2b" in h.get(id=pot["id"]).body
        assert "note:" not in h.get(id=prod["id"]).body

    def test_a_note_is_capped_at_500_characters(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        h.put(text="95", meta=self._meta(w, note="x" * 500))  # the cap itself is fine
        with pytest.raises(BadInput, match=r"meta\.note.*501 characters.*500"):
            h.put(text="95", meta=self._meta(w, note="x" * 501))
        items = self._items()
        items[1]["note"] = "y" * 501
        with pytest.raises(BadInput, match=r"items\[1\]\.note"):
            h.put(text="95", meta=self._meta(w), items=items)

    @staticmethod
    def _contract() -> dict[str, Any]:
        return build_external_source(
            producer="figrecipe",
            run_key="run-9",
            data=b'{"fe": {"pct": 95}}',
            path="outputs/result.json",
            encoding="json",
            selector="fe.pct",
            literal="95",
            unit="%",
            method="loaded ensemble",
        )

    def test_computed_source_is_stored_shown_and_verifiable(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        contract = self._contract()
        # a computed row needs no paper anchor — the source IS its evidence
        meta = self._meta(w, tier="computed", origin="computation")
        del meta["anchor"]
        meta["computed_source"] = contract
        body = h.put(text="95", meta=meta).body
        (mid,) = [int(m) for m in re.findall(r"^mx(\d+) ", body, re.M)]
        row = store.measure_detail(mid)
        assert row["meta"]["computed_source"] == contract
        shown = h.get(id=mid).body
        assert "computed source: external_result" in shown
        assert "figrecipe · run run-9" in shown
        assert "outputs/result.json · selector fe.pct" in shown
        assert f"fp {contract_fingerprint(contract)[:12]}" in shown
        assert verify_source(contract, data=b'{"fe": {"pct": 95}}') == []

    def test_computed_source_refusals_name_the_field(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        contract = self._contract()
        # the row's origin axis must say where the number was produced
        meta = self._meta(w, tier="computed", computed_source=contract)
        with pytest.raises(BadInput, match=r"meta\.origin") as ei:
            h.put(text="95", meta=meta)
        assert "'computation'" in str(ei.value)
        # a malformed contract is named, field by field
        meta = self._meta(
            w,
            tier="computed",
            origin="computation",
            computed_source={"schema": "nope"},
        )
        with pytest.raises(BadInput, match=r"meta\.computed_source") as ei:
            h.put(text="95", meta=meta)
        assert "schema" in str(ei.value)
        # the refusal wrote nothing
        assert store.search_measures(w["fe"], include_all=True).rows == []

    def test_computed_source_must_agree_with_the_row(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        """A contract pins THIS row's value: a row whose stated number or
        unit disagrees with the contract it carries would let an unrelated
        number ride on someone else's valid evidence."""
        contract = self._contract()
        base = self._meta(w, tier="computed", origin="computation")
        del base["anchor"]
        # value_num disagreeing with the pinned number refuses
        meta = dict(base, value_num=94)
        meta["computed_source"] = contract
        with pytest.raises(BadInput, match=r"meta\.computed_source") as ei:
            h.put(text="95", meta=meta)
        assert "pins 95" in str(ei.value) and "value_num" in str(ei.value)
        # a numeric literal that disagrees refuses even without value_num
        meta = dict(base)
        meta["computed_source"] = contract
        with pytest.raises(BadInput, match=r"meta\.computed_source") as ei:
            h.put(text="94", meta=meta)
        assert "literal" in str(ei.value)
        # a unit disagreement refuses
        meta = dict(base, reported_unit="ppm")
        meta["computed_source"] = contract
        with pytest.raises(BadInput, match=r"meta\.computed_source") as ei:
            h.put(text="95", meta=meta)
        assert "'%'" in str(ei.value) and "ppm" in str(ei.value)
        # a number row cannot carry a text/bool statement
        meta = dict(base, value_text="high")
        meta["computed_source"] = contract
        with pytest.raises(BadInput, match=r"meta\.computed_source"):
            h.put(text="95", meta=meta)
        # the refusals wrote nothing
        assert store.search_measures(w["fe"], include_all=True).rows == []
        # a matching row (value_num equal to the pinned number) writes
        meta = dict(base, value_num=95)
        meta["computed_source"] = contract
        body = h.put(text="95", meta=meta).body
        assert re.search(r"^mx\d+ ", body, re.M)

    def test_computed_source_text_and_bool_agreement(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        text_contract = build_external_source(
            producer="figrecipe",
            run_key="run-9",
            data=b'{"s": {"dump": "Cu 0 0 0"}}',
            path="outputs/result.json",
            encoding="json",
            selector="s.dump",
            literal="Cu 0 0 0",
            unit="1",
            method="structure dump",
        )
        bool_contract = build_external_source(
            producer="figrecipe",
            run_key="run-9",
            data=b'{"ok": true}',
            path="outputs/result.json",
            encoding="json",
            selector="ok",
            literal="true",
            unit="1",
            method="convergence check",
        )
        base = self._meta(w, tier="computed", origin="computation")
        del base["anchor"]
        # a text row citing the contract's text writes
        meta = dict(base, value_text="Cu 0 0 0", reported_unit="1")
        meta["computed_source"] = text_contract
        body = h.put(text="Cu 0 0 0", meta=meta).body
        assert re.search(r"^mx\d+ ", body, re.M)
        # a text row whose value_text disagrees refuses
        meta = dict(base, value_text="Cu 1 1 1", reported_unit="1")
        meta["computed_source"] = text_contract
        with pytest.raises(BadInput, match=r"meta\.computed_source"):
            h.put(text="Cu 0 0 0", meta=meta)
        # a numeric row cannot carry a text contract
        meta = dict(base, reported_unit="1")
        meta["computed_source"] = text_contract
        with pytest.raises(BadInput, match=r"meta\.computed_source") as ei:
            h.put(text="95", meta=meta)
        assert "text" in str(ei.value)
        # a bool row whose value_bool disagrees with the pinned text refuses
        meta = dict(base, value_bool=False, reported_unit="1")
        meta["computed_source"] = bool_contract
        with pytest.raises(BadInput, match=r"meta\.computed_source"):
            h.put(text="false", meta=meta)
        # a matching bool row writes
        meta = dict(base, value_bool=True, reported_unit="1")
        meta["computed_source"] = bool_contract
        body = h.put(text="true", meta=meta).body
        assert re.search(r"^mx\d+ ", body, re.M)

    def test_a_non_string_note_is_refused(
        self, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        with pytest.raises(BadInput, match=r"meta\.note.*not a string"):
            h.put(text="95", meta=self._meta(w, note=["a"]))
        items = self._items()
        items[0]["note"] = 3
        with pytest.raises(BadInput, match=r"items\[0\]\.note.*not a string"):
            h.put(text="95", meta=self._meta(w), items=items)

    def test_supersedes_through_put(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        first = h.put(text="95", meta=self._meta(w)).body
        found = re.search(r"^mx(\d+) ", first, re.M)
        assert found is not None
        old = int(found.group(1))
        h.put(text="96", meta=self._meta(w, supersedes=f"mx{old}"))
        assert store.measure_detail(old)["superseded_by"] is not None

    def test_derived_from_mx_handles_through_put(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        first = _output_id(h.put(text="95", meta=self._meta(w)).body)
        second = _output_id(
            h.put(text="96", meta=self._meta(w, derived_from=[f"mx{first}"])).body
        )
        assert store.measure_detail(second)["derived_from"] == [first]

    def test_dry_run_writes_nothing_and_previews_the_run(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        """gr727037: the flag used to be swallowed and the run wrote for
        real — an un-removable write passed off as a preview."""
        body = h.put(
            text="95", meta=self._meta(w), items=self._items(), dry_run=True
        ).body
        assert body.startswith("dry run — nothing written")
        assert "3 measure(s) would be written" in body
        assert "anchor_matched" in body
        # the product literal is not in the span: the preview flags it too
        assert "(new) anchor_mismatch" in body and "flagged:" in body
        assert store.search_measures(w["fe"], include_all=True).rows == []
        assert store.search_measures(w["potential"], include_all=True).rows == []
        # the same call without the flag still writes
        assert (
            "measure(s) written"
            in h.put(text="95", meta=self._meta(w), items=self._items()).body
        )

    def test_dry_run_inside_args_is_the_same_preview(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        body = h.put(text="95", meta=self._meta(w), args={"dry_run": True}).body
        assert "would be written" in body
        assert store.search_measures(w["fe"], include_all=True).rows == []
        # disagreeing spellings refuse as one argument
        with pytest.raises(BadInput, match="disagree"):
            h.put(text="95", meta=self._meta(w), dry_run=False, args={"dry_run": True})
        # a recheck-only args= key on a write refuses instead of dropping
        with pytest.raises(BadInput, match="mode='recheck'"):
            h.put(text="95", meta=self._meta(w), args={"papers": [w["paper"]]})

    def test_dry_run_still_fires_the_insert_refusals(
        self, store: Store, w: dict[str, Any], h: MeasureHandler
    ) -> None:
        h.put(text="95", meta=self._meta(w))
        with pytest.raises(BadInput, match="duplicate of measure"):
            h.put(text="95", meta=self._meta(w), dry_run=True)


@pytest.mark.parametrize("raw", [12, "12", "mx12", " MX12 "])
def test_measure_id_coercion_accepts_row_addresses(raw: str | int) -> None:
    from precis.handlers._measure_write import _measure_id

    assert MeasureHandler._coerce_id(raw) == 12
    assert _measure_id(raw, "meta", "supersedes") == 12


@pytest.mark.parametrize("raw", [True, 0, -1, "mx0", "mx-1", "pa12", "mx", "mx12x"])
def test_measure_id_coercion_refuses_invalid_addresses(raw: Any) -> None:
    from precis.handlers._measure_write import _measure_id

    with pytest.raises(BadInput, match="measure id"):
        MeasureHandler._coerce_id(raw)
    with pytest.raises(BadInput, match=r"meta\.derived_from"):
        _measure_id(raw, "meta", "derived_from")


def _output_id(body: str) -> int:
    found = re.search(r"^mx(\d+) output", body, re.M)
    assert found is not None, body
    return int(found.group(1))


class TestPutEditThroughTheVerbs:
    @pytest.fixture
    def verbs(self, runtime_with_store: Any) -> Any:
        from precis.tools import core

        core._runtime = runtime_with_store
        try:
            yield core
        finally:
            core._runtime = None

    @staticmethod
    def _text(out: Any) -> str:
        content = getattr(out, "content", None)
        return content[0].text if content else str(out)

    def _put(self, verbs: Any, w: dict[str, Any], **kw: Any) -> str:
        return self._text(
            verbs.put(
                kind="measure",
                text="95",
                meta=TestPutRun._meta(w),
                items=[
                    {
                        "measurand": "measurand/potential",
                        "literal": "-0.5",
                        "reported_unit": "V",
                    }
                ],
                **kw,
            )
        )

    def test_put_reason_reaches_the_revision_context(
        self,
        store: Store,
        w: dict[str, Any],
        verbs: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from precis.store.revision_context import current_revision_context

        seen: dict[str, Any] = {}
        real = Store.insert_measure

        def spy(self: Store, *a: Any, **kw: Any) -> Any:
            ctx = current_revision_context()
            seen["ctx"] = ctx and (ctx.reason, ctx.actor)
            with self.pool.connection() as conn:
                row = conn.execute(
                    "SELECT current_setting('precis.reason', true)"
                ).fetchone()
                seen["guc"] = row[0] if row else None
            return real(self, *a, **kw)

        monkeypatch.setattr(Store, "insert_measure", spy)
        out = self._put(verbs, w, reason="qu202467 pilot extraction")
        assert out.startswith("run run:"), out
        assert seen["ctx"] == ("qu202467 pilot extraction", "agent")
        assert seen["guc"] == "qu202467 pilot extraction"
        # no reason=: the verb names itself, as for edit
        self._put(verbs, w)
        assert seen["ctx"] == ('create {"path": "measure/put"}', "agent")

    def test_model_review_lands_current_and_shows_in_get(
        self, store: Store, w: dict[str, Any], verbs: Any
    ) -> None:
        mid = _output_id(self._put(verbs, w))
        out = self._text(
            verbs.edit(
                kind="measure",
                id=f"mx{mid}",
                review="model",
                verdict="approved",
                text="95 is printed in the anchor",
                meta={"model": "opus-5"},
            )
        )
        assert out.startswith(f"reviewed mx{mid}: review ") and "approved" in out
        (rv,) = store.reviews_for("measure", mid)
        assert (rv.verdict, rv.actor, rv.model, rv.current) == (
            "approved",
            "agent",
            "opus-5",
            True,
        )
        assert rv.content_sha[:12] in out
        shown = self._text(verbs.get(kind="measure", id=mid))
        assert "approved by agent / opus-5" in shown and "current" in shown
        assert "95 is printed in the anchor" in shown

    def test_two_reviews_append(
        self, store: Store, w: dict[str, Any], verbs: Any
    ) -> None:
        mid = _output_id(self._put(verbs, w))
        for verdict in ("rejected", "approved"):
            verbs.edit(
                kind="measure",
                id=mid,
                review="model",
                verdict=verdict,
                meta={"model": "opus-5"},
            )
        assert [r.verdict for r in store.reviews_for("measure", mid)] == [
            "approved",
            "rejected",
        ]

    def test_a_model_review_without_a_model_is_refused(
        self, store: Store, w: dict[str, Any], verbs: Any
    ) -> None:
        mid = _output_id(self._put(verbs, w))
        out = self._text(
            verbs.edit(kind="measure", id=mid, review="model", verdict="approved")
        )
        assert "error" in out.lower(), out
        assert "a model review must name its model" in out
        assert store.reviews_for("measure", mid) == []

    def test_a_human_review_over_the_verb_names_the_person(
        self, store: Store, w: dict[str, Any], verbs: Any
    ) -> None:
        mid = _output_id(self._put(verbs, w))
        out = self._text(
            verbs.edit(
                kind="measure",
                id=mid,
                review="human",
                verdict="approved",
                meta={"actor": "reto"},
            )
        )
        assert f"reviewed mx{mid}" in out and "by reto" in out, out
        (rv,) = store.reviews_for("measure", mid)
        assert (rv.actor, rv.model, rv.current) == ("reto", None, True)
        # no meta.actor: the single human identity, as for draft
        verbs.edit(kind="measure", id=mid, review="human", verdict="approved")
        assert store.reviews_for("measure", mid)[0].actor == "human"
        out = self._text(
            verbs.edit(
                kind="measure",
                id=mid,
                review="human",
                verdict="approved",
                meta={"actor": "reto", "model": "opus-5"},
            )
        )
        assert "a human review has no model" in out

    def test_a_non_review_edit_is_refused(
        self, store: Store, w: dict[str, Any], verbs: Any
    ) -> None:
        mid = _output_id(self._put(verbs, w))
        for kw in (
            {"mode": "replace", "text": "96"},
            {"meta": {"trusted": True}},
            {"find": "95", "text": "96"},
        ):
            out = self._text(verbs.edit(kind="measure", id=mid, **kw))
            assert "error" in out.lower() and "append-only" in out, out
            assert "supersedes" in out
        assert store.measure_detail(mid)["literal"] == "95"


class TestReviewHandler:
    @pytest.fixture
    def mid(self, store: Store, w: dict[str, Any], h: MeasureHandler) -> int:
        return _output_id(h.put(text="95", meta=TestPutRun._meta(w)).body)

    def test_a_person_may_review_without_a_model(
        self, store: Store, h: MeasureHandler, mid: int
    ) -> None:
        from precis.store.revision_context import revision_context

        with revision_context("manual", actor="reto"):
            out = h.edit(id=mid, review="human", verdict="rejected", text="why").body
        (rv,) = store.reviews_for("measure", mid)
        assert (rv.actor, rv.model, rv.verdict, rv.note) == (
            "reto",
            None,
            "rejected",
            "why",
        )
        assert f"review {rv.review_id} rejected by reto" in out

    def test_a_person_names_no_model(self, h: MeasureHandler, mid: int) -> None:
        from precis.store.revision_context import revision_context

        with revision_context("manual", actor="reto"):
            with pytest.raises(BadInput, match="a human review has no model"):
                h.edit(id=mid, review="human", verdict="approved", meta={"model": "x"})
            with pytest.raises(BadInput, match="a model review must name its model"):
                h.edit(id=mid, review="model", verdict="approved")
            with pytest.raises(BadInput, match="meta.actor names the person"):
                h.edit(
                    id=mid,
                    review="model",
                    verdict="approved",
                    meta={"model": "m", "actor": "reto"},
                )

    def test_a_review_without_a_verdict_is_refused(
        self, store: Store, h: MeasureHandler, mid: int
    ) -> None:
        with pytest.raises(
            BadInput, match="verdict='approved' or verdict='rejected'"
        ) as excinfo:
            h.edit(id=mid, review="model", meta={"model": "m"})
        assert '"verdict": "approved"' in (excinfo.value.next or "")
        assert store.reviews_for("measure", mid) == []

    def test_bad_verdicts_and_ids(self, h: MeasureHandler, mid: int) -> None:
        with pytest.raises(BadInput, match="approved or rejected"):
            h.edit(id=mid, review="model", verdict="retract", meta={"model": "m"})
        with pytest.raises(BadInput, match="'human' or 'model'"):
            h.edit(id=mid, review="cites", verdict="approved", meta={"model": "m"})
        with pytest.raises(BadInput, match="needs id"):
            h.edit(review="model", verdict="approved", meta={"model": "m"})
        with pytest.raises(NotFound, match="not found"):
            h.edit(id=999999, review="model", verdict="approved", meta={"model": "m"})

    def test_bad_review_meta_names_the_fix(self, h: MeasureHandler) -> None:
        """gr494831 M3: the append-only-review refusals carry ``next=``."""
        with pytest.raises(BadInput, match="non-empty model id") as excinfo:
            h.edit(id=1, review="model", verdict="approved", meta={"model": 5})
        assert "meta={'model'" in (excinfo.value.next or "")
        with pytest.raises(BadInput, match="non-empty name") as excinfo:
            h.edit(id=1, review="human", verdict="approved", meta={"actor": ""})
        assert "meta={'actor'" in (excinfo.value.next or "")


def test_search_text_matches_measurand_and_literal_not_just_subject(
    store: Store, w: dict[str, Any]
) -> None:
    """gr489581: 'ammonia faradaic efficiency' is free text — each word
    may hit the subject label, the measurand name, or the literal. Before
    this, words had to all be in the subject label and the query found
    nothing."""
    _fe_run(store, w, "80", "-0.5")
    got = store.search_measures(text="faradaic")
    assert got.rows, "measurand name 'Faradaic efficiency' must match"
    # A word in no label/name/literal still finds nothing.
    assert store.search_measures(text="zzznovelword").rows == []
    _put(store, w, "bond", "9.9", unit="Å", label="W slab")
    got = store.search_measures(text="9.9")
    assert [r["literal"] for r in got.rows] == ["9.9"]


def test_bound_sign_or_more_or_fewer_inclusive() -> None:
    from precis.handlers._measure_render import bound_sign

    lo = {"value_form": "lower_bound", "literal": "700 or more"}
    hi = {"value_form": "upper_bound", "literal": "5 or fewer"}
    assert bound_sign(lo) == "≥ "
    assert bound_sign(hi) == "≤ "
    assert bound_sign({**lo, "literal": "more than 700"}) == "> "
    assert bound_sign({**hi, "literal": "fewer than 5"}) == "< "
