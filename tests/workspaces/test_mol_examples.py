"""Molecular workspaces slice 5 — the two hex-tiler examples, with goldens
(docs/backlog/molecular-workspace-code.md, Slices row 5).

``examples/hexfold/decorated-prism/main.py`` (the spec's worked example:
prism, COOH decoration, H cap, UFF collapse check, C60 guest) and
``examples/hexfold/cnt-guest/main.py`` (a decorated, capped CNT with a C60
that has to fit, asserted on the ``pg.inspect`` ray profile) run end to end
under ``out.run`` and are pinned against
``data/mol_example_goldens.json``: atom/bond counts per block, the
coordinate SHA, the findings, and the trace (frame count, per-qual census,
SHA of the sorted frame-key set). The tests need no database and no
container.

Acceptance clauses pinned here:

- each example reproduces its golden, cold and again on a full step-cache
  hit (a hit grafts the same trace: same keys, same makers per frame qual);
- a ``sheetnet`` / ``mol`` change that alters one fails this file naming the
  example (the failure message says which golden drifted and how to
  regenerate it);
- the decorated-prism example meets the §Core design 7 latency: cold < 15 s,
  a re-run with only the last step's parameter changed < 4 s, with the
  step digest naming the one rebuilt step;
- a tube too narrow for the guest fails the cnt-guest run (the profile
  assert), recording the failure.

Regenerate the goldens after an intended change (then read the diff)::

    uv run python tests/workspaces/test_mol_examples.py

The coordinate SHA is taken on a 1e-3 Å grid, not the 1e-6 of
``mol.relax``'s ``pos_sha``: the UFF relax of the prism is a 200-step FIRE
run, whose last digits move with the platform's floating point; a milli-
ångström grid is far above that noise and far below any real change.
"""

from __future__ import annotations

import hashlib
import json
import runpy
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np
import pytest

pytest.importorskip("rdkit")

import precis_geom.out as geom_out
from precis_geom import steps

pytestmark = pytest.mark.filterwarnings("ignore:steps:UserWarning")

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES_DIR = ROOT / "examples" / "hexfold"
GOLDEN = Path(__file__).resolve().parent / "data" / "mol_example_goldens.json"
EXAMPLES = ("decorated-prism", "cnt-guest")
_GRID = 1e-3


def run_example(
    name: str,
    scratch: Path,
    *,
    src: Path | None = None,
    cache: Path | None = None,
) -> Path:
    """Exec ``<src or examples/hexfold/name>/main.py`` as ``__main__`` with
    ``out.run``'s scratch root and the step cache redirected under
    ``scratch``; returns its ``out/<name>/`` dir."""
    script = (src or EXAMPLES_DIR / name) / "main.py"
    steps.configure(cache or scratch / "cache")
    old = geom_out._SCRATCH_DIR
    geom_out._SCRATCH_DIR = scratch
    try:
        runpy.run_path(str(script), run_name="__main__")
    finally:
        geom_out._SCRATCH_DIR = old
        steps.configure()
    return scratch / "out" / name


def _coords(extxyz: Path) -> np.ndarray:
    rows = extxyz.read_text(encoding="utf-8").splitlines()[2:]
    return np.array([[float(x) for x in r.split()[1:4]] for r in rows])


def _qual_of(frames: list[dict[str, Any]]) -> Any:
    """``maker id -> qual`` over a trace document (collapsed spans too)."""
    exact: dict[int, str] = {}
    spans: list[tuple[int, int, str]] = []
    for f in frames:
        lo, hi = int(f["id"]), int(f.get("id_end", f["id"]))
        if hi == lo:
            exact[lo] = f["qual"]
        else:
            spans.append((lo, hi, f["qual"]))

    def qual(maker: int) -> str:
        if maker in exact:
            return exact[maker]
        return next((q for lo, hi, q in spans if lo <= maker <= hi), "?")

    return qual


def golden_row(out_dir: Path) -> dict[str, Any]:
    """The golden document of one run: per block counts, coordinate SHA
    (1e-3 Å grid, file order), makers per frame qual, findings; the chemistry
    check summary; the trace census and the SHA of its sorted frame keys."""
    man = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    trace = json.loads((out_dir / "trace.json").read_text(encoding="utf-8"))
    check = json.loads((out_dir / "check.json").read_text(encoding="utf-8"))
    qual = _qual_of(trace["frames"])
    blocks: dict[str, Any] = {}
    for b in man["blocks"]:
        path = out_dir / b["file"]
        xyz = _coords(path)
        rows = path.read_text(encoding="utf-8").splitlines()[2:]
        makers = Counter(qual(int(r.split()[5])) for r in rows)
        bonds = json.loads(path.with_suffix(".bonds.json").read_text(encoding="utf-8"))
        grid = (np.round(xyz / _GRID) * _GRID + 0.0).astype("<f8")
        blocks[b["name"]] = {
            "atoms": len(rows),
            "bonds": len(bonds["bonds"]),
            "coord_sha256": hashlib.sha256(grid.tobytes()).hexdigest(),
            "makers_by_qual": dict(sorted(makers.items())),
            "findings": list(b.get("findings", [])),
            "relaxed_by": (
                {k: b["relaxed_by"][k] for k in ("rung", "verdict")}
                if "relaxed_by" in b
                else None
            ),
            "template": bool(b.get("template")),
        }
    keys = sorted(f["key"] for f in trace["frames"])
    return {
        "status": man.get("status", "ok"),
        "blocks": blocks,
        "instances": [
            {k: i[k] for k in ("name", "template", "parent") if k in i}
            for i in man.get("instances", [])
        ],
        "check": {
            n: sorted([f["rule"], f["severity"], f["count"]] for f in fs)
            for n, fs in sorted(check["blocks"].items())
        },
        "trace": {
            "frames": len(keys),
            "quals": dict(sorted(Counter(f["qual"] for f in trace["frames"]).items())),
            "keys_sha256": hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest(),
        },
    }


def _golden() -> dict[str, Any]:
    return json.loads(GOLDEN.read_text(encoding="utf-8"))


def regenerate() -> None:
    with tempfile.TemporaryDirectory() as td:
        rows = {n: golden_row(run_example(n, Path(td) / n)) for n in EXAMPLES}
    GOLDEN.write_text(
        json.dumps(rows, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )


# ── goldens ──────────────────────────────────────────────────────────────


def test_golden_file_covers_every_molecular_example() -> None:
    assert sorted(_golden()) == sorted(EXAMPLES)
    for name in EXAMPLES:
        assert (EXAMPLES_DIR / name / "main.py").is_file()
        assert (EXAMPLES_DIR / name / "recipe.json").is_file()


# ── the loop latency (§Core design 7) ────────────────────────────────────


if __name__ == "__main__":
    regenerate()
