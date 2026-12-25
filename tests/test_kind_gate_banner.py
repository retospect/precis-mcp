"""The ``Kinds unavailable:`` line writes each reason once.

Every connecting agent reads the line in the MCP instructions. After a
copy one reason darks most kinds, and a ``kind (reason)`` pair per kind
repeated that reason once per kind.
"""

from __future__ import annotations

from precis.kind_gate import Loadability, format_unavailable


def _verdicts(*rows: tuple[str, bool, str | None]) -> dict[str, Loadability]:
    return {kind: Loadability(kind, loaded, reason) for kind, loaded, reason in rows}


def test_no_line_when_every_kind_loaded() -> None:
    assert format_unavailable({}) == ""
    assert format_unavailable(_verdicts(("memory", True, None))) == ""


def test_one_kind_keeps_its_reason_beside_it() -> None:
    line = format_unavailable(
        _verdicts(("patent", False, "prohibited"), ("memory", True, None))
    )
    assert line == "Kinds unavailable: patent (prohibited)."


def test_kinds_sharing_a_reason_name_it_once() -> None:
    line = format_unavailable(
        _verdicts(
            ("web", False, "not on the new layout yet"),
            ("math", False, "missing WOLFRAM_APP_ID"),
            ("paper", False, "not on the new layout yet"),
            ("patent", False, "prohibited"),
        )
    )
    assert line == (
        "Kinds unavailable: math (missing WOLFRAM_APP_ID); "
        "paper, web (not on the new layout yet); patent (prohibited)."
    )


def test_line_grows_by_the_kind_name_not_by_the_reason() -> None:
    reason = "not on the new layout yet"
    kinds = [f"kind{n:02d}" for n in range(55)]
    line = format_unavailable(_verdicts(*((kind, False, reason) for kind in kinds)))
    assert line.count(reason) == 1
    assert all(line.count(kind) == 1 for kind in kinds)
