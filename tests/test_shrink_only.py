"""The shrink-only baseline helper behind the module-split coupling ratchets
(``tests/_shrink_only.py``): parsing, both failure directions, the writer."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests import _shrink_only

HEADER = "What this is.\nMay only shrink.\n"


def test_render_and_load_round_trip(tmp_path: Path) -> None:
    counted = {"src/b.py": 3, "src/a.py": 1}
    path = tmp_path / "counted.txt"
    path.write_text(_shrink_only.render(HEADER, counted, counts=True), encoding="utf-8")
    assert path.read_text(encoding="utf-8").splitlines() == [
        "# What this is.",
        "# May only shrink.",
        "src/a.py 1",
        "src/b.py 3",
    ]
    assert _shrink_only.load(path) == counted

    pairs = {"src/a.py -> precis.pcb": 1, "src/a.py": 1}
    path.write_text(_shrink_only.render(HEADER, pairs, counts=False), encoding="utf-8")
    assert _shrink_only.load(path) == pairs


def test_growth_fails_and_names_the_fix() -> None:
    base = {"a.py": 2}
    for now in ({"a.py": 3}, {"a.py": 2, "new.py": 1}):
        with pytest.raises(AssertionError, match="grew. Do the fix."):
            _shrink_only.assert_shrink_only(
                now, base, what="X", fix="Do the fix.", test_file="test_x.py"
            )


def test_stale_entries_fail_until_lowered() -> None:
    base = {"a.py": 2, "gone.py": 1}
    with pytest.raises(AssertionError) as exc:
        _shrink_only.assert_shrink_only(
            {"a.py": 1}, base, what="X", fix="Do the fix.", test_file="test_x.py"
        )
    message = str(exc.value)
    assert "a.py: fell 2 -> 1" in message
    assert "gone.py: no longer offends" in message
    assert "-m tests.test_x --write" in message
    _shrink_only.assert_shrink_only(
        base, dict(base), what="X", fix="Do the fix.", test_file="test_x.py"
    )


def test_write_lowers_but_never_raises(tmp_path: Path) -> None:
    path = tmp_path / "baseline.txt"
    seed = _shrink_only.render(HEADER, {"a.py": 2, "b.py": 1}, counts=True)
    path.write_text(seed, encoding="utf-8")

    def write(now: dict[str, int]) -> None:
        _shrink_only.main(
            ["x", "--write"],
            scan=lambda: now,
            baseline=path,
            header=HEADER,
            counts=True,
        )

    write({"a.py": 1})
    assert _shrink_only.load(path) == {"a.py": 1}
    with pytest.raises(SystemExit, match="refusing to add or raise"):
        write({"a.py": 1, "c.py": 1})
    assert _shrink_only.load(path) == {"a.py": 1}
