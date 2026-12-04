"""The committed rows of the call-form trial are well formed and match the
README (``trials/mcpd``). No database and no ``claude`` CLI: the rows are read
from the file, and the kit's own ``table`` is run on the last batch."""

from __future__ import annotations

import importlib
import json
import re
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

KIT_DIR = Path(__file__).resolve().parents[1] / "trials" / "mcpd"
ROWS = KIT_DIR.parent / "results" / "mcpd.jsonl"
README = KIT_DIR / "README.md"

# The keys the kit's ``table`` reads from a row (``harness_error`` rows aside).
TABLE_KEYS = {
    "scenario",
    "arm",
    "model_asked",
    "batch",
    "done",
    "first_call_ok",
    "first_action_ok",
    "refused",
    "calls",
    "cost_usd",
    "seconds",
}

# Rows per batch, as the README's table states them.
BATCH_ROWS = {
    "harness-pilot": 64,
    "judge-check-calc-try0": 2,
    "judge-check-calc-try": 2,
    "judge-check-calc-try2": 2,
    "judge-check-20261204-mem": 6,
    "judge-check-20261204": 32,
    "judge-check-20261204-extra": 64,
    "s9full-pilot": 32,
    "s9full-full": 192,
    "s9full-r2": 192,
    "s9full-r3": 192,
    "s9full-r4": 192,
}


def _rows() -> list[dict[str, object]]:
    rows = []
    for n, text in enumerate(ROWS.read_text(encoding="utf-8").splitlines(), start=1):
        row = json.loads(text)
        assert isinstance(row, dict), f"line {n} is not a JSON object"
        rows.append(row)
    return rows


def test_every_line_is_one_object_with_the_keys_table_reads() -> None:
    lines = ROWS.read_text(encoding="utf-8").splitlines()
    assert lines and all(t.strip() for t in lines), "blank line in the rows file"
    for n, row in enumerate(_rows(), start=1):
        if "harness_error" in row:
            assert {"scenario", "arm", "model_asked", "batch"} <= row.keys(), n
        else:
            assert row.keys() >= TABLE_KEYS, f"line {n}: {TABLE_KEYS - row.keys()}"


def test_batches_and_row_counts_are_what_the_readme_states() -> None:
    rows = _rows()
    counts = Counter(str(r["batch"]) for r in rows)
    assert dict(counts) == BATCH_ROWS
    assert len(rows) == sum(BATCH_ROWS.values()) == 972
    readme = README.read_text(encoding="utf-8")
    assert "972 rows" in readme
    for batch, n in BATCH_ROWS.items():
        cells = re.search(rf"(?m)^\| `{re.escape(batch)}` \| (\d+) \|", readme)
        assert cells, f"README has no row for batch {batch}"
        assert int(cells.group(1)) == n, batch


@pytest.fixture
def kit(monkeypatch: pytest.MonkeyPatch) -> Iterator[ModuleType]:
    """The kit module, imported the way its script runs (``scenarios`` is a
    sibling import); skipped where its imports are not installed."""
    pytest.importorskip("mcp_dispatch.trials")
    pytest.importorskip("psycopg")
    pytest.importorskip("scipy.stats")
    # the kit sets this variable at import; monkeypatch restores it afterwards
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", "1")
    monkeypatch.syspath_prepend(str(KIT_DIR))
    names = ("kit", "scenarios")
    saved = {n: sys.modules.pop(n, None) for n in names}
    try:
        yield importlib.import_module("kit")
    finally:
        for n in names:
            sys.modules.pop(n, None)
            old = saved[n]
            if old is not None:
                sys.modules[n] = old


def test_table_runs_on_the_last_batch(kit: ModuleType) -> None:
    last = str(_rows()[-1]["batch"])
    assert last == "s9full-r4"
    text = kit.table(last)
    assert "### haiku" in text and "### sonnet" in text
    assert "- done: A 46/48, B 47/48" in text  # haiku, as the README states
    assert "- done: A 48/48, B 48/48" in text  # sonnet
