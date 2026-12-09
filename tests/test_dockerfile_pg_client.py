"""The dev image's lifted pg_dump matches the base image's Debian suite (gr8888249).

``docker/Dockerfile`` copies ``pg_dump`` and libpq out of a pgvector image.
The floating ``pg17`` tag moved to Debian trixie (glibc 2.41) while the base
is bookworm (glibc 2.36), so the binary aborted with ``GLIBC_2.38 not found``
and every schema test failed on a freshly built image. The source must be
the base's suite, pinned by digest (identical bytes on every host), carry the
test database's server major, and the build must run ``pg_dump --version``.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DOCKERFILE = REPO / "docker" / "Dockerfile"


def _text() -> str:
    return DOCKERFILE.read_text(encoding="utf-8")


def _arg(name: str) -> str:
    m = re.search(rf"^ARG {name}=(\S+)$", _text(), re.M)
    assert m, f"ARG {name} not found"
    return m.group(1)


def test_pg_client_source_is_the_base_suite_pinned_by_digest() -> None:
    suite = _arg("PYTHON_IMAGE").rsplit("-", 1)[1]
    image = _arg("PGCLIENT_IMAGE")
    assert image.endswith(f"-{suite}"), (
        f"{image} must be the {suite} variant to match the base image's libc"
    )
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", _arg("PGCLIENT_DIGEST"))


def test_pg_client_major_matches_the_test_database_server() -> None:
    major = re.search(r":pg(\d+)-", _arg("PGCLIENT_IMAGE"))
    assert major
    compose = (REPO / "docker" / "dev" / "compose.yaml").read_text(encoding="utf-8")
    assert f"image: pgvector/pgvector:pg{major.group(1)}" in compose
    assert f"/usr/lib/postgresql/{major.group(1)}/bin/pg_dump" in _text()


def test_copies_come_from_the_pinned_stage_and_build_runs_pg_dump() -> None:
    text = _text()
    assert not re.search(r"^COPY --from=pgvector/", text, re.M)
    assert re.search(r"^COPY --from=pgclient ", text, re.M)
    assert re.search(r"^RUN .*pg_dump --version", text, re.M)
