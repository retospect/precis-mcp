"""The validator's overlap floor is queryable and matches the skill's numbers."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from precis.structure import elements
from precis.structure.validate import overlap_floor


def test_overlap_floor_is_fraction_of_radii_sum() -> None:
    assert overlap_floor("Pd", "Pd") == pytest.approx(0.6 * 2.78)
    assert overlap_floor("C", "O") == pytest.approx(0.6 * 1.42)
    assert overlap_floor("He", "Pd") == pytest.approx(1.002)


def test_unknown_elements_use_default_radius() -> None:
    expected = 0.6 * 2 * elements.DEFAULT_RADIUS
    assert overlap_floor("Xx", "Yy") == pytest.approx(expected)
    assert overlap_floor("Xx", "Yy") == pytest.approx(1.80)


def test_skill_lists_every_validator_radius() -> None:
    skill = (
        Path(__file__).resolve().parents[1]
        / "src/precis/data/skills/precis-structure-help.md"
    ).read_text(encoding="utf-8")
    table = re.search(
        r"single-bond covalent radii \(Å; Cordero 2008\): (.*?)\n"
        r"#    Any other element uses (\d+\.\d+) Å",
        skill,
        re.DOTALL,
    )
    assert table is not None
    entries = table[1].removesuffix(".").replace("\n#    ", " ").split(", ")
    radii = {symbol: float(radius) for symbol, radius in map(str.split, entries)}
    assert len(entries) == len(radii)
    assert radii == elements._COVALENT_RADIUS
    assert float(table[2]) == elements.DEFAULT_RADIUS
