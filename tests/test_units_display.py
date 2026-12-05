"""Echo-on-write, TOON column units, prefunits, respond-in-kind —
the OPEN rounds of docs/backlog/pose-vector-units.md:

- ``understood:`` notes threaded from op quantity ingests to the handler
  (``op_notes_scope`` / ``apply_ops(notes=)``).
- ``format_quantity_column``: one common header unit per homogeneous
  column, per-value units when none fits.
- ``prefunits`` (per-call scope + sticky ``meta.prefunits``) and the
  respond-in-kind ``used`` units recorder.
"""

from __future__ import annotations

import math

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers.cad import CadHandler
from precis.store import Store
from precis.utils.units import (
    capture_used_units,
    format_quantity,
    format_quantity_column,
    format_vector,
    op_notes_scope,
    parse_prefunits,
    parse_quantity,
    prefunits_scope,
    sticky_prefunits_scope,
)

# ── echo on write ──────────────────────────────────────────────────────────


# ── format_quantity_column ─────────────────────────────────────────────────


def test_column_common_unit() -> None:
    unit, cells = format_quantity_column([3e-9, 5e-9, 2e-8], "length")
    assert unit == "nm"
    assert cells == ["3", "5", "20"]


def test_column_no_common_unit_falls_to_per_value() -> None:
    # 1 nm beside 1 km: no single unit keeps every mantissa readable.
    unit, cells = format_quantity_column([1e-9, 1e3], "length")
    assert unit is None
    assert cells == ["1 nm", "1 km"]


def test_column_prefunit_wins() -> None:
    unit, cells = format_quantity_column(
        [1e-9, 1e-3], "length", prefunits={"length": "m"}
    )
    assert unit == "m"
    assert cells == ["1e-09", "0.001"]


def test_column_none_and_zero_cells() -> None:
    unit, cells = format_quantity_column([None, 0.0, 2.5e-3], "length")
    assert unit == "mm"
    assert cells == ["", "0", "2.5"]


def test_column_angle_is_degrees() -> None:
    unit, cells = format_quantity_column([math.pi / 2, math.pi], "angle")
    assert unit == "deg"
    assert cells == ["90", "180"]


# ── prefunits + respond-in-kind ────────────────────────────────────────────


def test_parse_prefunits_forms() -> None:
    assert parse_prefunits("nm,deg,kg") == {
        "length": "nm",
        "angle": "deg",
        "mass": "kg",
    }
    assert parse_prefunits(["mm", "rad"]) == {"length": "mm", "angle": "rad"}
    assert parse_prefunits({"length": "in"}) == {"length": "in"}
    assert parse_prefunits(None) == {}
    assert parse_prefunits("") == {}


def test_parse_prefunits_rejects() -> None:
    with pytest.raises(BadInput, match="unknown unit"):
        parse_prefunits("frobnicate")
    with pytest.raises(BadInput, match="not a plain unit"):
        parse_prefunits("3 nm")
    with pytest.raises(BadInput, match="not a length unit"):
        parse_prefunits({"length": "deg"})
    with pytest.raises(BadInput, match="unknown dimension"):
        parse_prefunits({"time": "s"})


def test_prefunits_scope_renders_in_unit() -> None:
    with prefunits_scope({"length": "mm"}):
        assert format_quantity(3e-9, "length") == "3e-06 mm"
        assert format_vector([3e-9, 0, 0], "length") == "[3e-06 0 0] mm"
        assert format_quantity(math.pi / 2, "angle") == "90°"
    assert format_quantity(3e-9, "length") == "3 nm"


def test_used_units_record_and_conflict() -> None:
    used: dict = {}
    with capture_used_units(used):
        parse_quantity("3 mm", "length")
        parse_quantity("4 mm", "length")
    assert used == {"length": "mm"}
    with capture_used_units(used := {}):
        parse_quantity("3 mm", "length")
        parse_quantity("4 in", "length")
    assert used == {"length": None}  # conflicting → neutral


def test_precedence_call_over_used_over_sticky() -> None:
    used: dict = {}
    with capture_used_units(used), sticky_prefunits_scope({"length": "in"}):
        parse_quantity("3 mm", "length")
        # used (mm) beats sticky (in)
        assert format_quantity(3e-3, "length") == "3 mm"
        with prefunits_scope({"length": "cm"}):
            # per-call beats both
            assert format_quantity(3e-3, "length") == "0.3 cm"
        # explicit arg beats everything
        assert format_quantity(3e-3, "length", prefunits={"length": "m"}) == "0.003 m"


def test_rad_pref_on_angle() -> None:
    with prefunits_scope({"angle": "rad"}):
        assert format_quantity(math.pi / 2, "angle") == "1.5708 rad"
        assert format_vector([0, 0, math.pi / 2], "angle") == "[0 0 1.571] rad"


def test_bad_pref_falls_back_with_note() -> None:
    """A display preference that cannot convert must not fail the render
    (a committed write never dies on display) — it falls back to the
    canonical unit and leaves a note on the op-notes sink."""
    notes: list[str] = []
    with op_notes_scope(notes):
        got = format_quantity(3e-3, "length", prefunits={"length": "deg"})
        vec = format_vector([3e-3, 0, 0], "length", prefunits={"length": "deg"})
    assert got == "3 mm"
    assert vec == "[3 0 0] mm"
    assert any("not a length unit" in n for n in notes)


# ── tree-view units ────────────────────────────────────────────────────────


# ── pcb group_offset.rot ───────────────────────────────────────────────────


# ── end to end (store-backed) ──────────────────────────────────────────────


@pytest.fixture
def cad(store: Store) -> CadHandler:
    return CadHandler(hub=Hub(store=store))


def test_cad_prefunits_directive_and_per_call_override(cad: CadHandler) -> None:
    cad.put(
        id="flange",
        text="prefunits: l\nplate add cyl:r25mmh8mm",
    )
    resp = cad.get(id="flange", view="volume")
    # Sticky litre: ~15.7 ml shows as ~0.0157 l.
    assert "volume: 0.015" in resp.body and " l" in resp.body
    # Per-call wins over the DSL-declared sticky pref.
    resp = cad.get(id="flange", view="volume", args={"prefunits": "ml"})
    assert " ml" in resp.body and " l" not in resp.body.split(" ml")[0]


def test_cad_respond_in_kind_from_args(cad: CadHandler) -> None:
    cad.put(id="flange", text="plate add cyl:r25mmh8mm")
    resp = cad.get(id="flange", view="point", args={"p": ["0mm", "0mm", "4mm"]})
    # The caller's own unit (mm) becomes the column's header unit.
    assert "measure (mm)" in resp.body
