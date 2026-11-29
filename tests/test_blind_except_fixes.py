"""Typed-catch fallbacks narrowed under gr692049 keep their behaviour."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from precis.workers import axis_pass, card_describe


def test_card_describe_oversized_int_is_a_miss_not_a_crash() -> None:
    big = '{"n": ' + "9" * 6000 + "}"
    assert card_describe._description_object(big) is None
    ok = big + ' {"description": "fine"}'
    assert card_describe._description_object(ok) == {"description": "fine"}


def test_axis_pass_bad_timestamp_yaml_skips_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "bad.yaml").write_text("id: bad\nwhen: 2024-13-45\n", encoding="utf-8")
    (tmp_path / "good.yaml").write_text("id: good\n", encoding="utf-8")
    monkeypatch.setattr(axis_pass, "_AXES_DIR", tmp_path)
    ids = axis_pass.discover_axis_ids()
    assert "good" in ids
    assert "bad" not in ids


def test_tick_malformed_measure_row_keeps_other_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.handlers import _measure_render
    from precis.quest import tick

    def fake(row: dict[str, int | None], money: object = None) -> str:
        return f"line {row['k']}"

    monkeypatch.setattr(_measure_render, "result_line", fake)
    rows = [
        {"direction": "output", "k": 1},
        {"direction": "output", "k": None, "x": 1},
        {"direction": "output"},  # KeyError
    ]
    store = SimpleNamespace(measures_for=lambda _id: rows, money_tables=lambda: None)
    out = tick._finding_measure_lines(
        cast(Any, store), cast(Any, SimpleNamespace(id=1))
    )
    assert out[0] == "line 1"
    assert len(out) == 2
