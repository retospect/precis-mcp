"""gr690557: the test DB's max_connections must match across both compose files.

Under a full -n6 gate on a loaded host, peak connections saturate Postgres's
default 100 and excess connections are RST'd before accept, surfacing as
psycopg "server closed the connection unexpectedly" across every test dir
with nothing logged server-side. ``docker/dev/compose.yaml`` pins 150
(headroom without the ~300-backend OOM risk on a RAM-pressured host); the
mirror compose file is the fallback stack when the default registry is
unreachable and must not drift.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILES = (
    ROOT / "docker" / "dev" / "compose.yaml",
    ROOT / "docker" / "dev" / "compose.mirror.local.yaml",
)
TEST_DB_SERVICE = "precis-test-db"
EXPECTED_MAX_CONNECTIONS = 150


def _max_connections(compose_file: Path) -> int:
    doc = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
    command = doc["services"][TEST_DB_SERVICE]["command"]
    values = [
        int(item.partition("=")[2])
        for item in command
        if isinstance(item, str) and item.startswith("max_connections=")
    ]
    assert len(values) == 1, (
        f"{compose_file.name}: precis-test-db command must carry exactly one "
        f"max_connections flag, found {values}"
    )
    return values[0]


@pytest.mark.parametrize("compose_file", COMPOSE_FILES, ids=lambda p: p.name)
def test_max_connections_pinned(compose_file: Path) -> None:
    """Both stacks must pin the same value; single source of truth per file."""
    value = _max_connections(compose_file)
    assert value == EXPECTED_MAX_CONNECTIONS, (
        f"{compose_file.name}: max_connections={value} — must be "
        f"{EXPECTED_MAX_CONNECTIONS} like the sibling compose file (gr690557)"
    )


def test_compose_files_do_not_drift() -> None:
    """Directly fails when the two compose files' values differ."""
    values = [_max_connections(p) for p in COMPOSE_FILES]
    assert len(set(values)) == 1, (
        f"compose files disagree on max_connections: "
        f"{dict(zip([p.name for p in COMPOSE_FILES], values, strict=True))}"
    )
