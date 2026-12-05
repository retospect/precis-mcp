"""``precis_ws.out.board`` through the ``precis_geom._board`` seam, no pcb package.

``Board`` ships with precis-pcb (``precis_geom.pcb``). The seam answers
``is_board`` from ``sys.modules``, so a stand-in module registered under that
name stands for the real one: ``out.board`` must accept it, refuse the se
manifest rows afterwards, and ``finish`` must write the board's own manifest.
The module global ``out._board`` (the run's registered Board) once got
rebound to the seam module by an import of the same name, so the first
``out.board(...)`` of any run refused itself.
"""

from __future__ import annotations

import json
import sys
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from precis_ws import out


class _StandInBoard:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] | None = None

    def manifest(self, requests: Any) -> dict[str, Any]:
        self.requests = list(requests)
        return {"schema": "stand-in", "kind": "pcb", "requests": self.requests}


@pytest.fixture
def stand_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[_StandInBoard]:
    mod = types.ModuleType("precis_geom.pcb")
    mod.Board = _StandInBoard  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "precis_geom.pcb", mod)
    monkeypatch.setenv("PRECIS_WS_OUT_DIR", str(tmp_path / "out"))
    out._reset()
    yield _StandInBoard()
    out._reset()


def test_board_registers_the_run_and_finish_writes_its_manifest(
    stand_in: _StandInBoard, tmp_path: Path
) -> None:
    out.board(stand_in, requests=[{"op": "route"}])
    assert out._board is stand_in
    assert out._board_requests == [{"op": "route"}]
    out.finish()
    manifest = json.loads(
        (tmp_path / "out" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest == {
        "schema": "stand-in",
        "kind": "pcb",
        "requests": [{"op": "route"}],
    }
    assert stand_in.requests == [{"op": "route"}]


def test_a_board_run_refuses_the_se_manifest_rows(stand_in: _StandInBoard) -> None:
    out.board(stand_in)
    with pytest.raises(ValueError, match="pcb Board"):
        out.connect("a", "b")
    with pytest.raises(ValueError, match="pcb Board"):
        out.scenario("s1")


def test_board_refuses_a_value_that_is_not_a_board(stand_in: _StandInBoard) -> None:
    with pytest.raises(ValueError, match="want a precis_geom.pcb Board"):
        out.board(object())
    assert out._board is None


def test_board_without_the_pcb_package_refuses_every_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, "precis_geom.pcb", raising=False)
    out._reset()
    with pytest.raises(ValueError, match="want a precis_geom.pcb Board"):
        out.board(_StandInBoard())
    assert out._board is None
