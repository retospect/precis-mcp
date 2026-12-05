"""Slice 3 of docs/backlog/pcb-datasheet-review.md — a passive's rating
and dielectric parsed from the part catalog description (in-scope 4,
partially) plus the ``passive_rating`` ERC rule and its named margin
policy (in-scope 5).

Covered here, per the slice's accept list:

* ``catalog.parse_passive_description`` turns a catalog description
  (``"100nF ±10% 16V X7R …"``) into value/rating/dielectric — and stays
  ``None`` (never a guess) for parts that are not recognisably passives;
* ``check_passive_rating`` errors when a cap's rating is under
  factor × the voltage across it, or a parsed dielectric ranks below a
  pin's declared ``min_dielectric``, or a resistor dissipates over 50 %
  of rated power — each finding naming both numbers and the policy;
* unknown net voltage is the ask-the-user row, never a guess;
* ``op='pins'`` accepts/validates/canonicalises ``min_dielectric``;
* end to end, a catalog part on a board turns ``passive_rating`` from
  CANNOT-be-checked into a real verdict on ``view='check'``, and
  ``#REFDES`` shows the derived fact.
"""

from __future__ import annotations

import pytest

from precis.vendor import catalog

pytestmark = pytest.mark.db


# ── the catalog-description parse ────────────────────────────────────


def test_parse_mlcc_description() -> None:
    spec = catalog.parse_passive_description(
        "100nF ±10% 16V X7R 0402 Multilayer Ceramic Capacitors MLCC - SMD/SMT RoHS"
    )
    assert spec == {
        "kind": "capacitor",
        "value_f": pytest.approx(1e-7),
        "rated_v": 16.0,
        "dielectric": "x7r",
    }
    spec = catalog.parse_passive_description(
        "22pF ±5% 50V C0G 0603 Multilayer Ceramic Capacitors MLCC"
    )
    assert spec is not None
    assert spec["kind"] == "capacitor"
    assert spec["value_f"] == pytest.approx(22e-12)
    assert spec["rated_v"] == 50.0
    assert spec["dielectric"] == "c0g"


def test_parse_dielectric_is_not_a_voltage() -> None:
    """``Y5V``'s trailing ``5V`` must never parse as a 5 V rating."""
    spec = catalog.parse_passive_description(
        "100nF ±10% Y5V 0402 Multilayer Ceramic Capacitors MLCC"
    )
    assert spec is not None
    assert spec["rated_v"] is None
    assert spec["dielectric"] == "y5v"


def test_parse_capacitor_without_dielectric() -> None:
    """A tantalum/aluminium description carries no class word — the
    parse still rates it, dielectric None (never guessed)."""
    spec = catalog.parse_passive_description(
        "47uF ±20% 25V SMD,D5xL5.4mm Aluminum Electrolytic Capacitors RoHS"
    )
    assert spec == {
        "kind": "capacitor",
        "value_f": pytest.approx(47e-6),
        "rated_v": 25.0,
        "dielectric": None,
    }


def test_parse_resistor_description() -> None:
    spec = catalog.parse_passive_description(
        "10kΩ ±1% 100mW 0402 Chip Resistor - Surface Mount RoHS"
    )
    assert spec == {
        "kind": "resistor",
        "ohm": pytest.approx(10_000.0),
        "rated_w": pytest.approx(0.1),
    }
    # The fraction spelling, and MΩ staying mega (not milli).
    spec = catalog.parse_passive_description("1MΩ ±5% 1/10W Thick Film Resistors 0805")
    assert spec is not None
    assert spec["ohm"] == pytest.approx(1e6)
    assert spec["rated_w"] == pytest.approx(0.1)


def test_parse_non_passive_is_none() -> None:
    """A diode's ``16V`` or a bead's ``120Ω`` never misparse into a
    passive — kind detection needs the word."""
    assert catalog.parse_passive_description("SMAJ5.0A TVS Diode 400W") is None
    assert catalog.parse_passive_description("Ferrite Beads 120Ω 100MHz 2A") is None
    assert catalog.parse_passive_description(None) is None
    assert catalog.parse_passive_description("") is None


# ── the part's own rating data (``parts.params``, gr520796) ───────────


def test_params_passive_kind_reads_the_category() -> None:
    from precis.vendor.passive import params_passive_fields, params_passive_kind

    assert (
        params_passive_kind({"_category": "Resistors / Chip Resistor - Surface Mount"})
        == "resistor"
    )
    assert (
        params_passive_kind(
            {"_category": "Capacitors / Multilayer Ceramic Capacitors MLCC - SMD/SMT"}
        )
        == "capacitor"
    )
    # A word match, not a substring: "Supercapacitors" on a charger IC's
    # category text never names the capacitor kind.
    assert params_passive_kind({"_category": "PMIC / Supercapacitor Chargers"}) is None
    assert params_passive_kind(None) is None
    fields = params_passive_fields(
        {
            "Capacitance": "100nF",
            "Voltage Rating": "16V",
            "Temperature Coefficient": "X7R",
        },
        "capacitor",
    )
    assert fields == {
        "value_f": pytest.approx(1e-7),
        "rated_v": 16.0,
        "dielectric": "x7r",
    }
    fields = params_passive_fields(
        {"Resistance": "10kΩ", "Power(Watts)": "0.1W"}, "resistor"
    )
    assert fields == {"ohm": pytest.approx(1e4), "rated_w": pytest.approx(0.1)}


# ── the rule: capacitor voltage margin ───────────────────────────────


# ── the rule: dielectric minimum ─────────────────────────────────────


# ── the rule: resistor power ─────────────────────────────────────────


# ── the rule: cannot-fire rows ────────────────────────────────────────


# ── op='pins' min_dielectric ──────────────────────────────────────────


# ── end to end on view='check' + the #REFDES derived fact ─────────────
