"""Run under an arm's own environment (``uv run --project <worktree> python
trials/mcpd/migrate.py <dsn> [--apply]``): print the fingerprint of the
migrations that arm ships (the same hash tests/conftest.py stamps on its
template) and, with ``--apply``, migrate the database with them."""

import hashlib
import sys
from pathlib import Path

import precis
from precis.store import Migrator
from precis.store.migrate import _load_migrations

DIR = Path(precis.__file__).parent / "migrations"


def fingerprint() -> str:
    h = hashlib.sha256()
    for source in Migrator.discover_sources(DIR):
        try:
            files = _load_migrations(source)
        except FileNotFoundError:
            continue
        for f in files:
            for part in (f.plugin, f.version, f.checksum):
                h.update(part.encode("utf-8"))
                h.update(b"\0")
    return h.hexdigest()


if __name__ == "__main__":
    dsn = sys.argv[1]
    print("fingerprint", fingerprint())
    if "--apply" in sys.argv:
        Migrator(dsn, Migrator.discover_sources(DIR)).apply_all()
        print("migrated")
