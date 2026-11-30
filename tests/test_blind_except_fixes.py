"""Typed-catch fallbacks narrowed under gr692049 keep their behaviour."""

from __future__ import annotations

import logging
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


def test_tts_sweep_skips_a_dir_it_cannot_reclaim(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import os
    import time

    from precis.tts import render

    bad = tmp_path / "precis-tts-bad"
    good = tmp_path / "precis-tts-good"
    for d in (bad, good):
        d.mkdir()
        ts = time.time() - 4000
        os.utime(d, (ts, ts))

    def _run(cmd: list[str], **kw: Any) -> Any:
        if "precis-tts-bad" in cmd[-1]:
            raise OSError("spawn failed")
        return SimpleNamespace(returncode=3)  # scope not active

    with caplog.at_level(logging.DEBUG, logger="precis.tts.render"):
        render._reclaim_abandoned_scopes(
            tmp_path, own_unit="precis-tts-own", deadline_s=60, run=_run
        )
    assert bad.is_dir()  # skipped, not reclaimed
    assert not good.exists()  # the sweep went on to reclaim the rest
    assert any("sweep skipped" in r.getMessage() for r in caplog.records)


def test_tts_sweep_unexpected_error_reaches_the_logged_outer_catch(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import os
    import time

    from precis.tts import render

    bad = tmp_path / "precis-tts-bad"
    bad.mkdir()
    ts = time.time() - 4000
    os.utime(bad, (ts, ts))

    def _run(cmd: list[str], **kw: Any) -> Any:
        raise ValueError("not a reclaim error")

    with caplog.at_level(logging.DEBUG, logger="precis.tts.render"):
        render._reclaim_abandoned_scopes(
            tmp_path, own_unit="precis-tts-own", deadline_s=60, run=_run
        )
    assert bad.is_dir()
    messages = [r.getMessage() for r in caplog.records]
    assert any("sweep failed" in m for m in messages)
    assert not any("sweep skipped" in m for m in messages)


def test_deadlined_logs_a_raising_call(caplog: pytest.LogCaptureFixture) -> None:
    from precis import mcp_liveness

    def _boom() -> None:
        raise ValueError("nope")

    with caplog.at_level(logging.DEBUG, logger="precis.mcp_liveness"):
        out = mcp_liveness._deadlined(_boom, 5.0, "timed out")
    assert out is not None and out.startswith("ValueError: nope")
    assert any("probe call failed" in r.getMessage() for r in caplog.records)


def test_loop_line_unknown_and_logged_when_switch_read_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from precis.handlers.quest import QuestHandler
    from precis.workers import service_config

    def _boom(store: object) -> list[dict[str, str]]:
        raise RuntimeError("db down")

    monkeypatch.setattr(service_config, "dark_switch_states", _boom)
    with caplog.at_level(logging.DEBUG, logger="precis.handlers.quest"):
        line = QuestHandler._loop_line(cast(Any, SimpleNamespace(store=None)))
    assert line == "loop: unknown"
    assert any("dark-switch read failed" in r.getMessage() for r in caplog.records)
