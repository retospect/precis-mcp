"""Workspace import — structure-workspaces slice 0 acceptance
(docs/backlog/structure-workspaces.md, Slices row 0): importing the
fixture into a dev design makes blocks with full ``generated`` (incl.
``trace``); a re-import that drops a block retires it and
``restore_ref`` brings it back; a manifest with an unknown key refuses
naming it; a 25k-frame trace imports with ``trace.truncated``; goldens
pass on main.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any


def _trace_doc(sites: dict[int, tuple[str, int]]) -> dict[str, Any]:
    """A minimal schema-1 trace.json: a root plus one ``core`` frame per
    ``sites`` entry (frame id → its call-site file:line) — enough for the
    importer's frame→script-location join."""
    frames = [
        {
            "id": 0,
            "key": "root0000",
            "parent": None,
            "qual": "main",
            "file": "main.py",
            "line": 1,
            "occ": 0,
            "kind": "root",
            "args": {},
            "made": {},
            "touched": {},
        }
    ]
    for fid, (file, line) in sorted(sites.items()):
        frames.append(
            {
                "id": fid,
                "key": f"frame{fid:04d}",
                "parent": "root0000",
                "qual": "out.call",
                "file": file,
                "line": line,
                "occ": 0,
                "kind": "core",
                "args": {},
                "made": {},
                "touched": {},
            }
        )
    return {"schema": 1, "run": {"workspace": "hcol-test"}, "frames": frames}


def _write_out(
    tmp_path: Path,
    *,
    manifest: dict[str, Any],
    files: dict[str, str],
    trace: dict[str, Any] | None = None,
) -> Path:
    """Write a minimal ``out/`` tree: manifest.json + named files +
    optional trace.json. A rewrite replaces the whole tree — nothing
    from a previous call survives (gr514501)."""
    out = tmp_path / "out"
    if out.is_dir():
        shutil.rmtree(out)
    texts = {"manifest.json": json.dumps(manifest), **files}
    if trace is not None:
        texts["trace.json"] = json.dumps(trace)
    for rel, text in texts.items():
        p = out / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return out


def test_write_out_rewrite_drops_stale_files(tmp_path: Path) -> None:
    """gr514501: a second ``_write_out`` on the same ``tmp_path`` reflects
    only the new args — a trace.json or block file from the first call
    cannot linger."""
    manifest: dict[str, Any] = {"schema": 1, "blocks": []}
    out = _write_out(
        tmp_path,
        manifest=manifest,
        files={"blocks/a.cad": "a add cyl:r1mmh1mm\n"},
        trace=_trace_doc({}),
    )
    assert (out / "trace.json").is_file() and (out / "blocks/a.cad").is_file()
    out = _write_out(tmp_path, manifest=manifest, files={})
    assert (out / "manifest.json").is_file()
    assert not (out / "trace.json").exists()
    assert not (out / "blocks").exists()
