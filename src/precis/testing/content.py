"""Opt-in Content fixtures on the existing per-process disposable database.

Runner installs core and precis.content, as in the jobrun/docstore fixtures;
the existing fingerprinted template, clone and catalog-driven reset are reused.
Registry tables survive truncation, which is cheaper than replaying migrations.
Namespaces are tag records, so the three single-valued definitions are re-seeded
after a reset; preserving arbitrary records or aliases would leak test content.
All timestamp and expired-tag SQL for ported tests belongs in this module.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta
from importlib.resources import files
from typing import Any

import psycopg
from mcp_dispatch_pg import Content, MigrationError, Record, Runner
from mcp_dispatch_pg.derived import embedding_put, keyword_put, summary_put
from mcp_dispatch_pg.record import JSON
from psycopg import sql
from psycopg.conninfo import make_conninfo

from precis.content import MODULE, EmbedderAdapter
from precis.embedder import MockEmbedder
from precis.modules import host_modules
from precis.testing import db
from precis.utils.db import with_tcp_keepalive

ACTOR = "content-test"
FAKE_EMBEDDER = "content-test-8"
NAMESPACES = ("STATUS", "PRIO", "alert-state")


def migration_bytes() -> Iterator[tuple[str, bytes]]:
    """Fingerprint actual package SQL bytes, including newly added files."""
    for module in Runner(host_modules(only=("precis_content",))).modules:
        for path in sorted(module.directory.iterdir(), key=lambda p: p.name):
            if path.name.endswith(".sql"):
                yield f"{module.name}/{path.name}", path.read_bytes()


def migrate(dsn: str) -> None:
    """Use the package runner, with the fixture's bounded connection setup."""
    Runner(host_modules(only=("precis_content",))).migrate(
        with_tcp_keepalive(make_conninfo(dsn, connect_timeout=5))
    )


def reapply_module(connection: psycopg.Connection[Any]) -> None:
    """Exercise registry adoption independently of the runner's ledger skip."""
    # The first file adopts the rows as the copy leaves them, with placement open;
    # a later file then declares that a memory stands alone.
    connection.execute(
        "SELECT core.type_put(t.slug, t.code, t.module, t.history, t.purge, t.summary,"
        " t.retired_after, t.fields, t.derive, NULL)"
        " FROM core.type AS t WHERE t.slug = 'memory'"
    )
    connection.execute(
        "SELECT core.type_put(t.slug, t.code, t.module, t.history, t.purge, t.summary,"
        " t.retired_after, t.fields, ARRAY['vector','keyword','summary'], t.parents)"
        " FROM core.type AS t WHERE t.slug = 'tag'"
    )
    for path in sorted(MODULE.directory.iterdir(), key=lambda p: p.name):
        if path.name.endswith(".sql"):
            connection.execute(path.read_text(encoding="utf-8"), prepare=False)


def prepare_template(dsn: str) -> None:
    """Rebuild only a disposable template with a changed dispatch ledger.

    Legacy Migrator cannot detect or repair the independent runner's checksum
    mismatches. Rebuild both layouts together through the existing drop helper.
    Pending migrations need no rebuild; they are applied after legacy migrations.
    """
    try:
        Runner(host_modules(only=("precis_content",))).status(
            with_tcp_keepalive(make_conninfo(dsn, connect_timeout=5))
        )
    except MigrationError:
        db._drop_all_public_objects(dsn)


def seed_namespaces(connection: psycopg.Connection[Any]) -> None:
    """Re-seed namespace records after truncation without retaining test rows."""
    connection.execute(
        "INSERT INTO core.actor (slug) VALUES (%s) ON CONFLICT DO NOTHING", (ACTOR,)
    )
    writer = Content(connection, actor=ACTOR)
    for namespace in NAMESPACES:
        writer.put(
            "tag",
            title=namespace,
            data={"single": True},
            names=[("tag", namespace + ":")],
        )


@contextmanager
def content_connection() -> Iterator[psycopg.Connection[Any]]:
    """The store fixture's clone and reset, with core installed alongside it."""
    dsn = db._active_dsn()
    # A fresh_db test may have dropped core since session template setup.
    with psycopg.connect(with_tcp_keepalive(dsn), connect_timeout=5) as probe:
        row = probe.execute("SELECT to_regclass('core.record')").fetchone()
    if row == (None,):
        migrate(dsn)
        db._truncate_data_tables(dsn)
    with psycopg.connect(with_tcp_keepalive(dsn), connect_timeout=5) as connection:
        seed_namespaces(connection)
        connection.commit()
        try:
            yield connection
        finally:
            connection.rollback()


def bound_content(content_db: psycopg.Connection[Any]) -> Content:
    """Content with a registered, deterministic eight-dimensional embedder."""
    content_db.execute(
        "INSERT INTO core.embedder (name, dim) VALUES (%s, 8) "
        "ON CONFLICT (name) DO NOTHING",
        (FAKE_EMBEDDER,),
    )
    return Content(
        content_db,
        actor=ACTOR,
        embed=EmbedderAdapter(MockEmbedder(dim=8, model=FAKE_EMBEDDER)),
    )


def seed_memory(
    content: Content,
    *,
    title: str,
    text: str,
    tags: Sequence[str] = (),
    data: JSON = None,
) -> Record:
    """Put one memory through the same writer the ported handler will use."""
    return content.put("memory", title=title, text=text, tags=tags, data=data)


def seed_created_at(
    connection: psycopg.Connection[Any], record: int, at: datetime
) -> None:
    """Set a creation time the public writer deliberately chooses itself."""
    connection.execute(
        "UPDATE core.record SET created_at = %s WHERE id = %s", (at, record)
    )


def seed_retired(content: Content, record: int) -> Record:
    """Retire through the public operation, retaining its history and cascades."""
    content.retire(record)
    return content.get(record)[0]


def seed_tag_set_at(
    connection: psycopg.Connection[Any], *, record: int, tag: str, at: datetime
) -> None:
    """Set the time an already-applied tag was set."""
    row = connection.execute(
        "UPDATE core.tagging SET created_at = %s WHERE record = %s "
        "AND tag = (SELECT record FROM core.alias WHERE scheme = 'tag' AND value = %s) "
        "RETURNING tag",
        (at, record, tag),
    ).fetchone()
    if row is None:
        raise ValueError("Apply the named tag before setting its timestamp")


def seed_expired_tagging(
    connection: psycopg.Connection[Any], *, record: int, tag: str, at: datetime
) -> None:
    """Give an already-applied tag a past expiry, without sweeping it."""
    row = connection.execute(
        "UPDATE core.tagging SET expires_at = %s WHERE record = %s "
        "AND tag = (SELECT record FROM core.alias WHERE scheme = 'tag' AND value = %s) "
        "RETURNING tag",
        (at, record, tag),
    ).fetchone()
    if row is None:
        raise ValueError("Apply the named tag before setting its expiry")


def seed_age(
    connection: psycopg.Connection[Any],
    *,
    record: int,
    by: timedelta,
    namespace: str | None = None,
) -> None:
    """Move a record's creation time, or its tagging in ``namespace``, back by ``by``.

    One test transaction stamps every write with nearly the same time; this
    models a write made long before the next one.
    """
    if namespace is None:
        row = connection.execute(
            "UPDATE core.record SET created_at = created_at - %s WHERE id = %s "
            "RETURNING id",
            (by, record),
        ).fetchone()
    else:
        row = connection.execute(
            "UPDATE core.tagging SET created_at = created_at - %s "
            "WHERE record = %s AND namespace = %s RETURNING record",
            (by, record, namespace),
        ).fetchone()
    if row is None:
        raise ValueError("Create the record (and its tagging) before ageing it")


def seed_vector(connection: psycopg.Connection[Any], record: Record, text: str) -> None:
    """Model completed worker work independently of write-time embedding support."""
    embedding_put(
        connection,
        record=record.id,
        embedder=FAKE_EMBEDDER,
        part="body",
        vector=MockEmbedder(dim=8).embed_one(text),
        of_hash=record.hash,
    )


def seed_presentation(
    connection: psycopg.Connection[Any],
    record: Record,
    *,
    summary: str,
    keywords: Sequence[str],
) -> None:
    """Select a summary kind and seed fresh presentation artifacts."""
    connection.execute(
        "UPDATE core.type SET summary = %s WHERE slug = %s",
        ("content-test-summary", record.type),
    )
    summary_put(
        connection,
        record=record.id,
        kind="content-test-summary",
        text=summary,
        of_hash=record.hash,
        actor=ACTOR,
    )
    keyword_put(
        connection, record=record.id, terms=keywords, numbers=[], of_hash=record.hash
    )


def register_type(connection: psycopg.Connection[Any], *, type: str, code: str) -> None:
    """Register a disposable toy kind without putting catalog SQL in tests."""
    connection.execute(
        "INSERT INTO core.type (slug, code, module, history) VALUES (%s, %s, %s, true)",
        (type, code, "content-test"),
    )


def attention_reads(connection: psycopg.Connection[Any], record: int) -> int:
    """Read the counter independently of another attention-marking call."""
    row = connection.execute(
        "SELECT reads FROM core.attention WHERE record = %s", (record,)
    ).fetchone()
    return 0 if row is None else int(row[0])


def data_counts(connection: psycopg.Connection[Any]) -> dict[str, int]:
    """Count disposable core rows, including all derived and auxiliary data."""
    tables = (
        "record",
        "alias",
        "tagging",
        "state",
        "attention",
        "embedding",
        "event",
        "work",
        "link",
        "summary",
        "keyword",
        "blob",
    )
    counts = {}
    for table in tables:
        row = connection.execute(
            sql.SQL("SELECT count(*) FROM core.{}").format(sql.Identifier(table))
        ).fetchone()
        assert row is not None
        counts[table] = row[0]
    return counts


def derive_work_rows(
    connection: psycopg.Connection[Any], record: int
) -> list[tuple[str, str, datetime | None, str | None]]:
    """Inspect queue outcomes without decoding PostgreSQL's infinity timestamp."""
    return connection.execute(
        "SELECT artifact, state, CASE WHEN state <> 'failed' THEN due_at END, error"
        " FROM core.work WHERE record = %s ORDER BY artifact",
        (record,),
    ).fetchall()


def derive_result_rows(
    connection: psycopg.Connection[Any], record: int
) -> dict[str, Any]:
    """Read exact stored artifact groups independently of presentation selection."""
    vectors = connection.execute(
        "SELECT embedder, part, vector::text, of_hash FROM core.embedding"
        " WHERE record = %s ORDER BY embedder, part",
        (record,),
    ).fetchall()
    return {
        "vectors": [
            (model, part, json.loads(vector), hash)
            for model, part, vector, hash in vectors
        ],
        "keywords": connection.execute(
            "SELECT terms, numbers, of_hash FROM core.keyword WHERE record = %s",
            (record,),
        ).fetchall(),
        "summaries": connection.execute(
            "SELECT kind, text, of_hash FROM core.summary WHERE record = %s ORDER BY kind",
            (record,),
        ).fetchall(),
    }


def registry_rows(
    connection: psycopg.Connection[Any], *, links: bool = False
) -> dict[str, dict[str, Any]]:
    """Read registry definitions without putting SQL in fixture tests."""
    table = "link_type" if links else "type"
    rows = connection.execute(
        sql.SQL("SELECT slug, to_jsonb(t) FROM core.{} t ORDER BY slug").format(
            sql.Identifier(table)
        )
    ).fetchall()
    return dict(rows)


def layout_tables(connection: psycopg.Connection[Any]) -> set[tuple[str, str]]:
    """The two layouts' table names, read through the catalog."""
    return set(
        connection.execute(
            "SELECT schemaname, tablename FROM pg_tables "
            "WHERE schemaname IN ('public', 'core')"
        ).fetchall()
    )


def copied_registry_rows(
    connection: psycopg.Connection[Any], *, links: bool = False
) -> dict[str, dict[str, Any]]:
    """Execute the copy's actual registry statements into temporary tables.

    Only destination names change. The copy's code helper is also temporary,
    so neither its bookkeeping schema nor any core row is changed.
    """
    source = (
        files("precis.port")
        .joinpath("sql", "01_registries.sql")
        .read_text(encoding="utf-8")
    )
    if links:
        table = "expected_content_links"
        connection.execute(
            "CREATE TEMP TABLE content_link_map (old_type text PRIMARY KEY, "
            "new_type text NOT NULL, reverse boolean NOT NULL) ON COMMIT DROP"
        )
        mapping = (
            "INSERT INTO port.link_type_map"
            + source.split("INSERT INTO port.link_type_map", 1)[1].split(
                "INSERT INTO pg_temp.port_link_type", 1
            )[0]
        )
        connection.execute(
            mapping.replace("port.link_type_map", "pg_temp.content_link_map")
        )
        query = (
            "INSERT INTO pg_temp.port_link_type"
            + source.split("INSERT INTO pg_temp.port_link_type", 1)[1].split(
                "SELECT port.keep_registry", 1
            )[0]
        )
        query = query.replace("port.link_type_map", "pg_temp.content_link_map")
        kind = "link_type"
    else:
        table = "expected_content_types"
        helper = (
            "CREATE FUNCTION port.code"
            + source.split("CREATE FUNCTION port.code", 1)[1].split(
                "-- Known transient keys", 1
            )[0]
        )
        connection.execute(helper.replace("port.code", "pg_temp.content_code"))
        query = (
            "WITH codes(slug, code) AS"
            + source.split("WITH codes(slug, code) AS", 1)[1].split(
                "SELECT port.keep_registry", 1
            )[0]
        )
        query = query.replace("port.code", "pg_temp.content_code")
        kind = "type"
    connection.execute(
        sql.SQL("CREATE TEMP TABLE {} (LIKE core.{}) ON COMMIT DROP").format(
            sql.Identifier(table), sql.Identifier(kind)
        )
    )
    connection.execute(
        query.replace(
            f"INSERT INTO pg_temp.port_{kind}", f"INSERT INTO pg_temp.{table}"
        )
    )
    return dict(
        connection.execute(
            sql.SQL("SELECT slug, to_jsonb(t) FROM pg_temp.{} t").format(
                sql.Identifier(table)
            )
        ).fetchall()
    )
