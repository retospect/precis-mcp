"""Content's opt-in foundation shares the legacy clone without sharing content."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content, Runner

import precis.content as api
import precis.testing.db as fixtures
from precis.embedder import MockEmbedder
from precis.store import Store
from precis.testing.content import (
    ACTOR,
    copied_registry_rows,
    data_counts,
    layout_tables,
    migration_bytes,
    reapply_module,
    registry_rows,
    seed_created_at,
    seed_expired_tagging,
    seed_memory,
    seed_retired,
    seed_vector,
)


def test_the_adapter_keeps_the_model_name_and_batch_vectors() -> None:
    backend = MockEmbedder(dim=8, model="fixture-model")
    adapter = api.EmbedderAdapter(backend)
    assert adapter.name == "fixture-model"
    assert adapter(["one", "two"]) == backend.embed(["one", "two"])
    assert all(len(vector) == 8 for vector in adapter(["one", "two"]))


def test_the_module_registers_only_after_core() -> None:
    modules = Runner([api.MODULE]).modules
    assert [module.name for module in modules] == ["core", "precis_content"]
    assert api.MODULE.requires == ("core",)
    assert all(data for _, data in migration_bytes())


def test_only_the_opt_in_fingerprint_reads_dispatch_migrations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import precis.testing.content as helpers

    monkeypatch.setattr(
        helpers, "migration_bytes", lambda: iter([("core/one", b"one")])
    )
    ordinary = fixtures._migration_fingerprint()
    before = fixtures._migration_fingerprint(content=True)
    monkeypatch.setattr(
        helpers, "migration_bytes", lambda: iter([("core/one", b"two")])
    )
    assert fixtures._migration_fingerprint() == ordinary
    assert fixtures._migration_fingerprint(content=True) != before


def test_the_fingerprint_reads_the_bytes_of_both_modules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import precis.testing.content as helpers

    directory = tmp_path / "migrations"
    directory.mkdir()
    migration = directory / "0001_probe.sql"
    migration.write_text("SELECT 1;", encoding="utf-8")
    runner = SimpleNamespace(
        modules=[SimpleNamespace(name="core", directory=directory)]
    )
    monkeypatch.setattr(helpers, "Runner", lambda _: runner)
    assert list(migration_bytes()) == [("core/0001_probe.sql", b"SELECT 1;")]
    migration.write_text("SELECT 2;", encoding="utf-8")
    assert list(migration_bytes()) == [("core/0001_probe.sql", b"SELECT 2;")]


@pytest.mark.db
def test_both_layouts_exist_in_one_database(
    content_db: psycopg.Connection[Any],
) -> None:
    tables = layout_tables(content_db)
    assert {("public", "refs"), ("public", "chunks"), ("core", "record")} <= tables


@pytest.mark.db
def test_old_and_core_writes_succeed_without_appearing_in_the_other_layout(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
) -> None:
    paper = store.insert_ref(kind="paper", slug="layout-paper", title="Legacy paper")
    memory = seed_memory(content, title="Core memory", text="Separate content")
    assert store.get_ref(kind="paper", id=paper.id) is not None
    assert content.get(memory.id)[0].title == "Core memory"
    assert content.find(types="memory", q="Legacy paper", by="words") == []
    assert all(ref.title != "Core memory" for ref in store.list_refs(kind="memory"))
    assert "paper" not in registry_rows(content_db)


@pytest.mark.db
def test_reset_removes_every_core_data_row_and_keeps_registry_definitions(
    content_db: psycopg.Connection[Any],
    content: Content,
) -> None:
    before = registry_rows(content_db)
    memory = seed_memory(
        content, title="Temporary", text="Temporary body", tags=["STATUS:open"]
    )
    content.name(memory.id, "fixture", "temporary")
    content.state(memory.id, "memory.fixture", {"temporary": True})
    content.get(memory.id, mark="read")
    seed_vector(content_db, memory, "Temporary body")
    content_db.commit()
    counts = data_counts(content_db)
    assert all(
        counts[table] > 0
        for table in ("record", "alias", "tagging", "state", "attention", "embedding")
    )
    content_db.rollback()
    fixtures._truncate_data_tables(fixtures._active_dsn())
    assert all(count == 0 for count in data_counts(content_db).values())
    assert registry_rows(content_db) == before
    assert before["memory"]["history"] is True


@pytest.mark.db
def test_memory_and_tag_types_equal_the_rows_the_copy_writes(
    content_db: psycopg.Connection[Any],
) -> None:
    # The content module registers memory under module memory and tag under
    # core; rows other modules or test kinds register are not its own.
    actual = {
        slug: row
        for slug, row in registry_rows(content_db).items()
        if row.get("module") in ("memory", "core")
    }
    copied = copied_registry_rows(content_db)
    expected = {slug: dict(copied[slug]) for slug in ("memory", "tag")}
    # The copy leaves placement open; the module declares that a memory stands alone.
    expected["memory"]["parents"] = []
    expected["tag"]["derive"] = ["vector"]
    expected["memory"]["derive"] = ["vector", "summary", "summary_vector@summary"]
    witness = actual.pop("seal")
    assert witness["code"] == "sl"
    assert not any(witness[k] for k in ("history", "purge", "derive", "parents"))
    assert actual == expected


@pytest.mark.db
def test_every_registered_link_type_equals_the_copy_definition(
    content_db: psycopg.Connection[Any],
) -> None:
    actual = registry_rows(content_db, links=True)
    copied = copied_registry_rows(content_db, links=True)
    extra = set(actual) - set(copied)
    assert extra <= {
        "seals",
        "mentions",
        "started-from",
        "participant",
        "uses-skill",
        "blocked-by",
        "blocks",
    }
    assert actual["seals"]["single"] and actual["seals"]["src_types"] == ["seal"]
    assert actual["seals"]["dst_types"] == ["memory"]
    for slug in set(actual) & set(copied):
        assert actual[slug] == copied[slug], slug


@pytest.mark.db
def test_equal_registry_rows_are_unchanged_when_the_module_runs_again(
    content_db: psycopg.Connection[Any],
) -> None:
    before = (
        registry_rows(content_db),
        registry_rows(content_db, links=True),
        data_counts(content_db),
    )
    reapply_module(content_db)
    assert (
        registry_rows(content_db),
        registry_rows(content_db, links=True),
        data_counts(content_db),
    ) == before


@pytest.mark.db
def test_an_unreachable_embedding_service_is_asked_once_and_then_left_alone(
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.embedder import EmbedderUnavailable

    asked: list[str] = []

    class Down:
        def __init__(self, url: str, **_: Any) -> None:
            asked.append(url)

        @property
        def model(self) -> str:
            raise EmbedderUnavailable("all embedder endpoints failed")

    monkeypatch.setattr(api, "RemoteEmbedder", Down)
    monkeypatch.setattr(api, "_embedder_asked_again_at", 0.0)
    monkeypatch.setattr(
        api,
        "load_config",
        lambda: SimpleNamespace(
            embedder="remote",
            embedder_url="http://embedder.invalid",
            embedder_interactive_timeout=1.0,
            embedder_interactive_max_retries=0,
        ),
    )
    content_db.execute(
        "INSERT INTO core.embedder (name, dim) VALUES ('probe-model', 4) "
        "ON CONFLICT DO NOTHING"
    )
    first = api.bind(content_db, actor="agent")
    second = api.bind(content_db, actor="agent")
    assert first._embed is None and second._embed is None
    assert asked == ["http://embedder.invalid"]

    monkeypatch.setattr(api, "_embedder_asked_again_at", 0.0)
    api.bind(content_db, actor="agent")
    assert len(asked) == 2


@pytest.mark.db
def test_bind_without_a_configured_embedder_refuses_meaning_search(
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        api,
        "load_config",
        lambda: SimpleNamespace(embedder="remote", embedder_url=None),
    )
    content = api.bind(content_db, actor=ACTOR)
    with pytest.raises(ValueError, match="Supply embed"):
        content.find(types="memory", q="memory", by="meaning")


@pytest.mark.db
def test_a_put_memory_is_found_by_meaning_with_the_fake_embedder(
    content: Content,
) -> None:
    memory = seed_memory(content, title="Meaning", text="A deterministic memory")
    hits = content.find(types="memory", q="A deterministic memory", by="meaning")
    assert isinstance(hits, list)
    assert [hit.id for hit in hits] == [memory.id]


@pytest.mark.db
def test_the_fake_embedder_finds_a_memory_after_worker_embedding(
    content_db: psycopg.Connection[Any],
    content: Content,
) -> None:
    memory = seed_memory(content, title="Meaning", text="A deterministic memory")
    seed_vector(content_db, memory, "A deterministic memory")
    hits = content.find(types="memory", q="A deterministic memory", by="meaning")
    assert isinstance(hits, list)
    assert [hit.id for hit in hits] == [memory.id]


@pytest.mark.db
def test_the_seeding_helpers_support_old_retired_and_expired_state(
    content_db: psycopg.Connection[Any],
    content: Content,
) -> None:
    past = datetime.now(UTC) - timedelta(days=30)
    memory = seed_memory(content, title="Old", text="Old memory", tags=["STATUS:open"])
    seed_created_at(content_db, memory.id, past)
    seed_expired_tagging(content_db, record=memory.id, tag="STATUS:open", at=past)
    assert content.get(memory.id)[0].created_at == past
    assert "STATUS:open" not in content.get(memory.id)[0].tags
    assert seed_retired(content, memory.id).retired_at is not None


@pytest.mark.db
@pytest.mark.parametrize("namespace", ["STATUS", "PRIO", "alert-state"])
def test_single_valued_namespaces_replace_the_previous_value(
    content: Content,
    namespace: str,
) -> None:
    memory = seed_memory(
        content, title="Tagged", text="Tagged memory", tags=[f"{namespace}:first"]
    )
    content.tag(memory.id, add=[f"{namespace}:second"])
    assert content.get(memory.id)[0].tags == [f"{namespace}:second"]
