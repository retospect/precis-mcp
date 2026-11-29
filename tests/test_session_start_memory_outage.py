"""gr676999: the outage-memory.md notice goes to the entry's own session.

``scripts/hooks/session-start-memory.sh`` used to print "integrate them" to
every session while ``outage-memory.md`` was non-empty. An entry now belongs
to the session its heading names (``## <UTC date-time> <session name>``): the
full notice prints for this session's own entries and for orphans (older than
24 h, or no parseable leading stamp); another session's entry younger than
24 h gets one line.

No database: ``PRECIS_MEMORY_CLI`` points at a stub that prints one summary
line, ``PRECIS_HARNESS_MEMORY_MD`` at a fixture ``MEMORY.md`` carrying the
graph marker, ``PRECIS_SESSION_NAME`` is this session's name.
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the session-start hook is a POSIX bash script"
)

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK = REPO_ROOT / "scripts" / "hooks" / "session-start-memory.sh"

ME = "seat-me"
OTHER = "seat-other"
SUMMARY = "🧠 memory: 1 live thread — stub"
FULL_PREFIX = "outage-memory.md has "
FULL_TAIL = (
    " — integrate them into the graph (remember skill), "
    "then remove those entries from the file"
)


def _full(n: int, name: str = ME) -> str:
    where = f' to ingest here (written as "{name}", older than 24 h, or undated)'
    return f"{FULL_PREFIX}{n} entries{where}{FULL_TAIL}"


def _foreign(n: int) -> str:
    return f"outage-memory.md: {n} entries from other sessions, theirs to ingest"


def _undated(n: int) -> str:
    return f"outage-memory.md: {n} entries have no date and time"


def _stamp(**ago: float) -> str:
    return (datetime.now(UTC) - timedelta(**ago)).strftime("%Y-%m-%dT%H:%MZ")


def _entry(heading: str, fact: str = "a fact") -> str:
    return f"## {heading}\n{fact}\n\n"


def _run(tmp_path: Path, outage: str | bytes, **env_extra: str):
    mem = tmp_path / "mem"
    mem.mkdir(exist_ok=True)
    memory_md = mem / "MEMORY.md"
    memory_md.write_text("<!-- memory-index: graph -->\n", encoding="utf-8")
    data = outage.encode("utf-8") if isinstance(outage, str) else outage
    (mem / "outage-memory.md").write_bytes(data)
    stub = tmp_path / "stub-precis"
    stub.write_text(
        '#!/usr/bin/env bash\n[ "$1" = memory ] && echo "' + SUMMARY + '"\nexit 0\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    env = {
        **os.environ,
        "PRECIS_DATABASE_URL": "postgresql://unused@localhost:1/none",
        "PRECIS_MEMORY_CLI": str(stub),
        "PRECIS_MEMORY_CACHE": str(tmp_path / "cache" / "memory-index.md"),
        "PRECIS_HARNESS_MEMORY_MD": str(memory_md),
        "PRECIS_SESSION_NAME": ME,
        **env_extra,
    }
    proc = subprocess.run(
        ["bash", str(HOOK)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.rstrip("\n").splitlines()
    assert lines[0] == SUMMARY
    return lines[1:]


def test_own_entry_gets_the_full_notice_and_a_young_foreign_one_a_line(
    tmp_path: Path,
) -> None:
    outage = _entry(f"{_stamp(minutes=30)} {ME}") + _entry(f"{_stamp(hours=1)} {OTHER}")
    assert _run(tmp_path, outage) == [_full(1), _foreign(1)]


def test_foreign_entry_older_than_24h_is_an_orphan_with_the_full_notice(
    tmp_path: Path,
) -> None:
    outage = _entry(f"{_stamp(hours=25)} {OTHER}")
    lines = _run(tmp_path, outage)
    assert lines == [_full(1)]
    # the notice names the session the hook matched on (PRECIS_SESSION_NAME)
    assert f'written as "{ME}"' in lines[0]


def test_foreign_entry_one_hour_old_is_one_line_only(tmp_path: Path) -> None:
    outage = _entry(f"{_stamp(hours=1)} {OTHER}")
    assert _run(tmp_path, outage) == [_foreign(1)]


def test_undated_entry_is_an_orphan_with_the_no_date_line(tmp_path: Path) -> None:
    outage = _entry(f"{OTHER} no stamp here")
    assert _run(tmp_path, outage) == [_full(1), _undated(1)]


def test_the_24_hour_edge_follows_the_stamp(tmp_path: Path) -> None:
    young = _entry(f"{_stamp(hours=23, minutes=50)} {OTHER}")
    old = _entry(f"{_stamp(hours=24, minutes=10)} {OTHER}")
    assert _run(tmp_path, young + old) == [_full(1), _foreign(1)]


def test_own_entry_older_than_24h_counts_once_in_the_full_notice(
    tmp_path: Path,
) -> None:
    outage = _entry(f"{_stamp(hours=30)} {ME}") + _entry(f"{_stamp(hours=2)} {ME}")
    assert _run(tmp_path, outage) == [_full(2)]


@pytest.mark.parametrize(
    "heading",
    [
        "2026-13-45T25:61Z seat-other",  # shaped like a stamp, not a time
        "2026-11-14 19:35 seat-other",  # no T, no Z
        "2026-11-14T19:35 seat-other",  # no Z: not provably UTC
        "2026-11-14T19:35Zseat-other",  # no space before the name
        "yesterday seat-other",
        "",
    ],
)
def test_malformed_headings_fall_back_to_undated_and_never_fail(
    tmp_path: Path, heading: str
) -> None:
    assert _run(tmp_path, _entry(heading)) == [_full(1), _undated(1)]


def test_stamp_with_seconds_and_crlf_line_endings_parse(tmp_path: Path) -> None:
    fresh = _stamp(minutes=10).replace("Z", ":07Z")
    outage = (
        f"## {fresh} {OTHER}\r\nfact\r\n\r\n## {_stamp(minutes=5)} {ME}\r\nfact\r\n"
    )
    assert _run(tmp_path, outage) == [_full(1), _foreign(1)]


def test_session_name_defaults_to_the_launch_dir_basename(tmp_path: Path) -> None:
    outage = _entry(f"{_stamp(hours=1)} my-worktree")
    env = {"CLAUDE_PROJECT_DIR": str(tmp_path / "x" / "my-worktree")}
    mine = _run(tmp_path, outage, PRECIS_SESSION_NAME="", **env)
    # PRECIS_SESSION_NAME set but empty falls through to the directory name.
    assert mine == [_full(1, "my-worktree")]
    other = _run(tmp_path, outage, PRECIS_SESSION_NAME="", CLAUDE_PROJECT_DIR="/a/b")
    assert other == [_foreign(1)]


def test_no_entries_means_no_notice(tmp_path: Path) -> None:
    assert _run(tmp_path, "free text, no headings\n") == []
    assert _run(tmp_path, "") == []
    assert _run(tmp_path, b"\xff\xfe## not utf8\n") == []
