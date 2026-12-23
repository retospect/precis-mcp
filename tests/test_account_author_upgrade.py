"""An account with no prior contributions can write after a host upgrade."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.migrate import Runner as ModuleRunner

from precis import modules
from precis.port import runner
from precis.store import Store
from precis.testing.content import seed_archived_actor
from precis.users import hash_password
from tests.test_port_copy import _connect, _rows, _snapshot
from tests.test_port_copy import copy_database as copy_database
from tests.test_port_copy import old_database as old_database


@pytest.mark.db
def test_existing_copy_gets_only_missing_account_authors(
    old_database: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = Store.connect(old_database, min_size=1, max_size=2)
    try:
        for login in ("alice", "bob"):
            store.create_web_user(
                login=login, abbrev=login[:2], password=hash_password("test password")
            )
    finally:
        store.close()
    with _connect(old_database) as conn:
        seed_archived_actor(conn, "user:bo", "Existing author")

    # Run the real copy, with only the five original Content migrations.
    registered = modules.host_modules()
    content = next(m for m in registered if m.name == "precis_content")
    for source in content.directory.iterdir():
        if source.name.endswith(".sql") and source.name[:4] <= "0005":
            (tmp_path / source.name).write_text(
                source.read_text(encoding="utf-8"), encoding="utf-8"
            )
    assert len(list(tmp_path.glob("*.sql"))) == 5
    with monkeypatch.context() as patch:
        previous = [
            replace(m, directory=tmp_path) if m is content else m for m in registered
        ]
        patch.setattr(runner, "host_modules", lambda: previous)
        runner.Runner().run(old_database)

    untouched = ("public", "job", "port")
    snapshot = _snapshot(old_database, untouched)
    actors_sql = "SELECT slug, description, created_at FROM core.actor ORDER BY slug"
    before = _rows(old_database, actors_sql)
    assert not any(row["slug"] == "user:al" for row in before)
    assert any(
        row["slug"] == "user:bo" and row["description"] == "Existing author"
        for row in before
    )
    prior = _rows(old_database, "SELECT * FROM core.migration ORDER BY module, version")
    upgrade = ModuleRunner(registered)
    applied = upgrade.migrate(old_database)
    assert [(m.module, m.version) for m in applied] == [
        ("precis_content", n) for n in (6, 7, 8, 9)
    ]
    assert upgrade.migrate(old_database) == []
    after = _rows(old_database, actors_sql)
    assert [row for row in after if row["slug"] != "user:al"] == before
    assert len(after) == len(before) + 1
    assert prior == _rows(
        old_database,
        "SELECT * FROM core.migration WHERE module <> 'precis_content' OR version < 6 ORDER BY module, version",
    )
    assert _snapshot(old_database, untouched) == snapshot
    with _connect(old_database) as conn:
        row = Content(conn, actor="user:al").put("memory", text="First contribution")
        assert row.created_by == "user:al"
