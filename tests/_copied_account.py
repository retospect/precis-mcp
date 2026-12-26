"""An existing account and its key memory on the real ported schema."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from precis.config import PrecisConfig
from precis.port.runner import Runner
from precis.runtime import PrecisRuntime
from precis.store import Migrator, Store
from precis.store.revision_context import revision_context
from precis.testing.content import boot_hub
from precis.tools import core
from precis.users import WebUser, hash_password

Account = tuple[Store, WebUser, PrecisRuntime]


@pytest.fixture
def copied_account(
    copy_database: str,
    port_source_migrations: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Iterator[Account]:
    """Close all clients for the copy, then start a single Memory host."""
    sources = Migrator.discover_sources(port_source_migrations)
    Migrator(copy_database, sources).apply_all()
    original = Store.connect(copy_database, min_size=1, max_size=3)
    try:
        alice = original.create_web_user(
            login="alice", abbrev="al", password=hash_password("test password")
        )
        assert alice.key_memory_id is not None
        # The port imports registered and historically observed authors.
        if getattr(request, "param", "returning") == "returning":
            with revision_context(actor=f"user:{alice.abbrev}"):
                original.insert_ref(kind="memory", slug=None, title="An earlier note")
    finally:
        original.close()

    runner = Runner()
    runner.check(copy_database)
    assert len(runner.run(copy_database)) == len(runner.steps)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    monkeypatch.setenv("PRECIS_SEARCH_TRACES", "0")
    store = Store.connect(copy_database, min_size=1, max_size=5)
    try:
        hub = boot_hub(store)
        assert hub.copied_database
        runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
        monkeypatch.setattr(core, "_runtime", runtime)
        yield store, alice, runtime
    finally:
        store.close()
