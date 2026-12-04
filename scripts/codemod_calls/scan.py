"""One layer's proposed file contents and diagnostics against the original.

A layer receives a worktree-relative path and the unmodified source. Offsets
are character offsets into that source, even when earlier edits remove lines.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile


@dataclass(frozen=True)
class Issue:
    offset: int
    reason: str
    source: str


@dataclass
class ScanResult:
    text: str
    calls: int
    prose: int
    issues: list[Issue]


@dataclass
class FileScan:
    path: Path
    source: str
    result: ScanResult

    def diagnostics(self) -> list[str]:
        lines: list[str] = []
        for issue in self.result.issues:
            line = self.source.count("\n", 0, issue.offset) + 1
            example = json.dumps(issue.source, ensure_ascii=False)
            lines.append(f"{self.path}:{line}: {issue.reason}: {example}")
        return lines


def scan_file(path: Path, transform: Callable[[Path, str], ScanResult]) -> FileScan:
    # Do not let universal-newline translation change a file outside an edit.
    source = path.read_bytes().decode("utf-8")
    try:
        result = transform(path, source)
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    return FileScan(path, source, result)


def write_file(scan: FileScan) -> None:
    """Replace a changed file atomically, retaining its permission bits."""
    if scan.source == scan.result.text:
        return
    path = scan.path
    with NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        staged_path = Path(staged.name)
    try:
        staged_path.write_bytes(scan.result.text.encode("utf-8"))
        staged_path.chmod(stat.S_IMODE(path.stat().st_mode))
        if path.is_symlink() or path.read_bytes() != scan.source.encode("utf-8"):
            raise ValueError(f"{path}: changed since the scan, rerun the command")
        os.replace(staged_path, path)
    finally:
        staged_path.unlink(missing_ok=True)
