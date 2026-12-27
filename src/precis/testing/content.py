"""Opt-in Content fixtures on the existing per-process disposable database.

Runner installs core and precis.content, as in the jobrun/docstore fixtures;
the existing fingerprinted template, clone and catalog-driven reset are reused.
Registry tables survive truncation, which is cheaper than replaying migrations.
Namespaces are tag records, so the three single-valued definitions are re-seeded
after a reset; preserving arbitrary records or aliases would leak test content.
All timestamp and expired-tag SQL for ported tests belongs in this module.

The second half is the kit a core kind's own test file uses. The proof that a
kind left the old layout is physical, not a reading of the code: every old
Store door raises (forbid_old_doors), the old content tables are renamed away
for the transaction (old_tables_renamed), and the statements a call sent are
recorded and searched (RecordingConnection, assert_no_old_tables).
check_core_kind runs the checks every core kind owes, so a kind's test file
holds one call and then that kind's own behaviour.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import json
import re
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta
from importlib.resources import files
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, cast
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, MigrationError, Record, Runner
from mcp_dispatch_pg.derived import embedding_put, keyword_put, summary_put
from mcp_dispatch_pg.record import JSON
from mcp_dispatch_pg.registry import link_type_put
from psycopg import sql
from psycopg.conninfo import make_conninfo

from precis.content import MODULE, EmbedderAdapter
from precis.embedder import MockEmbedder
from precis.modules import host_modules
from precis.testing import db
from precis.utils.db import with_tcp_keepalive

if TYPE_CHECKING:
    from mcp_dispatch_pg.content._types import Embed

    from precis.content.handler import ContentHandler
    from precis.dispatch import Hub
    from precis.runtime import PrecisRuntime
    from precis.store import Store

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
        " t.retired_after, t.fields, ARRAY['vector','keyword','summary'], NULL)"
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


def seed_archived_actor(
    connection: psycopg.Connection[Any], slug: str, description: str
) -> None:
    """Create an author on the original layout before exercising the port."""
    connection.execute(
        "INSERT INTO public.actors (slug, description) VALUES (%s, %s)",
        (slug, description),
    )


def seed_archived_definition(connection: psycopg.Connection[Any], record: int) -> None:
    """Mark a stored endpoint as a definition before reading its evidence."""
    connection.execute(
        "INSERT INTO public.groundings "
        "(target_kind, target_id, grounding, definition_sha, recorded_by, actor_type) "
        "VALUES ('ref', %s, 'defined', 'fixture', 'fixture', 'human')",
        (record,),
    )


def seed_archived_derivations(
    conn: psycopg.Connection[Any], chunk: int, ref: int
) -> None:
    """Seed both failure rows and their claims on one pre-copy paper chunk."""
    conn.execute(
        "INSERT INTO chunk_embeddings (chunk_id,embedder,status,last_error,ref_id,kind) "
        "VALUES (%s, 'bge-m3','failed','timeout',%s,'paper')",
        (chunk, ref),
    )
    conn.execute(
        "INSERT INTO chunk_summaries (chunk_id,summarizer,status,last_error) "
        "VALUES (%s,'llm-v1','failed','empty summary')",
        (chunk,),
    )
    conn.execute(
        "INSERT INTO chunk_claims (chunk_id,artifact) VALUES (%s, 'bge-m3'),(%s,'llm-v1')",
        (chunk, chunk),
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


def register_evidence_types(connection: psycopg.Connection[Any]) -> None:
    """Disposable profiles for tests of optional plugin citations."""
    connection.execute(
        """INSERT INTO core.type(slug,code,module,history,parents)
           VALUES ('conv','cv','chat',true,NULL),
                  ('conv_turn','ct','chat',false,'{conv}'),
                  ('paper','pa','corpus',true,NULL),
                  ('corpus_passage','cpa','corpus_aux',true,'{paper}')"""
    )


def reserve_copied_group(connection: psycopg.Connection[Any]) -> None:
    """Match the empty group reservation made by the legacy copy runner."""
    connection.execute(
        """INSERT INTO core.type(slug,code,module,derive)
           VALUES ('group','gp','core',ARRAY['vector','keyword','summary'])"""
    )


def register_type(connection: psycopg.Connection[Any], *, type: str, code: str) -> None:
    """Register a disposable toy kind without putting catalog SQL in tests."""
    connection.execute(
        "INSERT INTO core.type (slug, code, module, history) VALUES (%s, %s, %s, true)",
        (type, code, "content-test"),
    )


@contextmanager
def temporary_registry(
    dsn: str,
    *,
    types: Sequence[tuple[str, str]] = (),
    links: Sequence[str] = (),
) -> Iterator[None]:
    """Commit missing registry rows for a cross-connection test, then remove them.

    Subprocess tests open their own pool and cannot see uncommitted rows in the
    rolled-back ``content_db`` transaction; registry tables also survive
    per-test truncation, so rows added here are deleted on exit.
    """
    added_types: list[str] = []
    added_links: list[str] = []
    try:
        with psycopg.connect(
            with_tcp_keepalive(dsn), autocommit=True, connect_timeout=5
        ) as conn:
            existing_types = registry_rows(conn)
            for slug, code in types:
                if slug not in existing_types:
                    register_type(conn, type=slug, code=code)
                    added_types.append(slug)
            existing_links = registry_rows(conn, links=True)
            for slug in links:
                if slug not in existing_links:
                    link_type_put(conn, slug=slug)
                    added_links.append(slug)
        yield
    finally:
        if added_links or added_types:
            with psycopg.connect(
                with_tcp_keepalive(dsn), autocommit=True, connect_timeout=5
            ) as conn:
                for slug in reversed(added_links):
                    conn.execute("DELETE FROM core.link_type WHERE slug = %s", (slug,))
                for slug in reversed(added_types):
                    conn.execute("DELETE FROM core.type WHERE slug = %s", (slug,))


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


# ── the core-kind kit ────────────────────────────────────────────────

#: The old content tables a served core kind must never touch.
OLD_TABLES = ("refs", "ref_tags", "tags", "chunks", "links")
#: The Store doors onto those tables that a ported caller could still reach.
OLD_DOORS = (
    "tx",
    "get_ref",
    "insert_ref",
    "stamp_ref_meta",
    "retire_ref",
    "add_tag",
    "remove_tag",
    "add_link",
    "tags_for",
    "links_for",
    "resolve_handle",
    "fetch_refs_by_ids",
    "kind_for_slug",
)
OLD_CHUNK_DOORS = ("insert_chunks", "list_chunks_for_ref")
#: What a copied database answers for a kind it does not serve.
NOT_ON_NEW_LAYOUT = "not on the new layout yet"
#: Every door of ContentHandler; a kind's class declares, it defines none of them.
DOORS = (
    "get",
    "search",
    "put",
    "edit",
    "delete",
    "tag",
    "link",
    "eye",
    "records",
    "edges",
    "find_records",
    "search_hits",
    "put_system",
    "record_type",
)

# These three names mean the old tables wherever a statement holds them.
_OLD_NAME = re.compile(r"\b(?:refs|ref_tags|chunks)\b", re.IGNORECASE)
# ``tags`` and ``links`` are also ordinary words in core SQL (columns, aliases,
# a WITH name), so for every old table the statement is read: a name counts
# where a relation stands, unqualified or in ``public``, quoted or not.
_SQL_SKIP = re.compile(r"--[^\n]*|/\*.*?\*/|'(?:''|[^'])*'|(\$\w*\$).*?\1", re.DOTALL)
_SQL_TOKEN = re.compile(r'"(?:[^"]|"")*"|[A-Za-z_][A-Za-z0-9_$]*|[^\sA-Za-z_"]')
_BEFORE_RELATION = frozenset(
    {"from", "join", "into", "update", "table", "truncate", "copy"}
)
_RELATION_WORDS = frozenset({"only", "if", "exists", "table", "lateral"})
_ENDS_FROM_ITEM = frozenset(
    {
        "where",
        "join",
        "inner",
        "left",
        "right",
        "full",
        "cross",
        "natural",
        "on",
        "using",
        "group",
        "order",
        "having",
        "window",
        "limit",
        "offset",
        "union",
        "except",
        "intersect",
        "returning",
        "set",
        "values",
        "for",
    }
)


def _sql_name(token: str) -> str:
    """An identifier as PostgreSQL resolves it: quoted as written, else folded."""
    if token.startswith('"'):
        return token[1:-1].replace('""', '"')
    return token.lower()


def old_tables_named(statement: str) -> list[str]:
    """The old content tables a statement names where a relation stands.

    Comments, string literals and dollar-quoted bodies are not read. A name
    the statement itself defines in WITH is that statement's own.
    """
    # A comment is white space; a literal stays one token, so a value never
    # joins the words on either side of it.
    bare = _SQL_SKIP.sub(
        lambda found: " " if found[0].startswith(("--", "/*")) else " ? ", statement
    )
    tokens = _SQL_TOKEN.findall(bare)
    lowered = [token.lower() for token in tokens]
    count = len(tokens)

    def word(index: int) -> bool:
        return index < count and (
            tokens[index][0] == '"'
            or tokens[index][0].isalpha()
            or tokens[index][0] == "_"
        )

    own = {
        _sql_name(tokens[i])
        for i in range(1, count - 2)
        if word(i)
        and lowered[i + 1] == "as"
        and lowered[i + 2] in ("(", "materialized", "not")
        and lowered[i - 1] in ("with", "recursive", ",")
    }
    named: list[str] = []

    def relation(index: int) -> int:
        """Read one relation at ``index``; return the index after it."""
        while index < count and lowered[index] in _RELATION_WORDS:
            index += 1
        if not word(index):
            return index
        schema: str | None = None
        name = _sql_name(tokens[index])
        index += 1
        if index + 1 < count and tokens[index] == "." and word(index + 1):
            schema, name = name, _sql_name(tokens[index + 1])
            index += 2
        if name in OLD_TABLES and (
            schema == "public" or (schema is None and name not in own)
        ):
            named.append(name)
        return index

    for i, token in enumerate(lowered):
        if token not in _BEFORE_RELATION or tokens[i].startswith('"'):
            continue
        if token == "from" and i and lowered[i - 1] == "distinct":
            continue  # IS [NOT] DISTINCT FROM compares values
        after = relation(i + 1)
        # A FROM list: skip each item's alias and read the next item.
        while token in ("from", "truncate"):
            if after < count and lowered[after] == "as":
                after += 1
            if word(after) and lowered[after] not in _ENDS_FROM_ITEM:
                after += 1
            if after < count and tokens[after] == ",":
                after = relation(after + 1)
            else:
                break
    return named


def forbid_old_doors(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every old Store door fail the test that reaches it."""
    for name in OLD_DOORS:
        monkeypatch.setattr(
            store, name, Mock(side_effect=AssertionError(f"old store call {name}"))
        )
    monkeypatch.setattr(
        store,
        "chunks",
        SimpleNamespace(
            **{
                name: Mock(side_effect=AssertionError(f"old store call chunks.{name}"))
                for name in OLD_CHUNK_DOORS
            }
        ),
    )


def old_tables_renamed(connection: psycopg.Connection[Any]) -> None:
    """Rename the old content tables away until the transaction rolls back.

    Raw SQL on an old table then fails with UndefinedTable, whoever sends it.
    """
    connection.execute("SET LOCAL lock_timeout = '5s'")
    for table in OLD_TABLES:
        connection.execute(
            sql.SQL("ALTER TABLE public.{} RENAME TO {}").format(
                sql.Identifier(table), sql.Identifier(f"{table}_frozen_test")
            )
        )


def _statement(query: Any, connection: psycopg.Connection[Any]) -> str:
    if isinstance(query, sql.Composable):
        return query.as_string(connection)
    if isinstance(query, bytes):
        return query.decode("utf-8")
    return str(query)


class RecordingCursor:
    """Record statements sent through a cursor, including context-manager use."""

    def __init__(self, cursor: Any, statements: list[str]) -> None:
        self._cursor = cursor
        self._statements = statements

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)

    def __enter__(self) -> RecordingCursor:
        self._cursor.__enter__()
        return self

    def __exit__(self, *args: Any) -> Any:
        return self._cursor.__exit__(*args)

    def execute(self, query: Any, *args: Any, **kwargs: Any) -> RecordingCursor:
        self._statements.append(_statement(query, self._cursor.connection))
        self._cursor.execute(query, *args, **kwargs)
        return self


class RecordingConnection:
    """Forward the fixture connection while recording both SQL entry points."""

    def __init__(self, connection: psycopg.Connection[Any]) -> None:
        self._connection = connection
        self.statements: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
        self.statements.append(_statement(query, self._connection))
        return self._connection.execute(query, *args, **kwargs)

    def cursor(self, *args: Any, **kwargs: Any) -> RecordingCursor:
        return RecordingCursor(
            self._connection.cursor(*args, **kwargs), self.statements
        )

    def commit(self) -> None:
        """Keep the fixture's transaction open.

        Code that borrows a pooled connection may commit its own work (the
        tool-call ledger does after every dispatch). Here that connection is
        the test's one transaction, which the fixture rolls back: a commit
        would make the test's rows and renamed tables permanent.
        """


def recording_content(
    recording: RecordingConnection,
    actor: str = ACTOR,
    *,
    viewer: str | None = None,
    groups: Sequence[int] | None = None,
    embed: Embed | None = None,
) -> Content:
    """A ``Content`` whose every statement the recorder sees.

    The one place a kind test turns the recorder into a connection: no test
    file carries its own ``type: ignore`` for it.
    """
    return Content(
        # Sound: the recorder forwards every attribute (__getattr__) and both
        # SQL entry points to the real connection; only its type differs.
        cast("psycopg.Connection[Any]", recording),
        actor=actor,
        viewer=viewer,
        groups=groups,
        embed=embed,
    )


def assert_no_old_tables(statements: Sequence[str]) -> None:
    """Fail when a recorded statement names an old content table.

    The recorder also runs where the tables are not renamed away, so this
    reads unqualified and quoted names too (``FROM tags``,
    ``"public"."links"``), not only the spellings a rename would break.
    """
    touched = [
        statement
        for statement in statements
        if _OLD_NAME.search(statement) or old_tables_named(statement)
    ]
    assert not touched, touched


def copied_ledger(
    connection: psycopg.Connection[Any], *, complete: bool = True
) -> None:
    """Seed the copy runner's ledger with its real step identities.

    ``complete=False`` leaves the last step out: a copy that has not finished.
    """
    from precis.port.runner import Runner as CopyRunner

    connection.execute("CREATE SCHEMA IF NOT EXISTS port")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS port.step (step integer PRIMARY KEY, "
        "started timestamptz NOT NULL, finished timestamptz, rows_written bigint, "
        "checksum text NOT NULL)"
    )
    steps = CopyRunner().steps
    for step in steps if complete else steps[:-1]:
        connection.execute(
            "INSERT INTO port.step(step, checksum, started, finished, rows_written) "
            "VALUES (%s, %s, clock_timestamp(), clock_timestamp(), 0)",
            (step.step, step.checksum),
        )


def prepare_boot(
    monkeypatch: pytest.MonkeyPatch,
    store: Store,
    connection: Any,
    *,
    enabled: str,
    plugins: Sequence[Any] = (),
) -> None:
    """Point a boot at the fixture transaction, with ``enabled`` as the switch.

    The store lends ``connection`` for every checkout, no embedder is asked,
    and the handler entry points are exactly ``plugins`` (objects with
    ``name`` and ``load()``), so installed plugins do not enter the test.
    """
    import precis.content as api
    import precis.dispatch as dispatch

    monkeypatch.setenv("PRECIS_CORE_KINDS", enabled)
    monkeypatch.setenv("PRECIS_DEFAULT_TAGS", "")
    monkeypatch.setenv("PRECIS_SEARCH_TRACES", "0")
    monkeypatch.setattr(
        store, "pool", SimpleNamespace(connection=lambda: nullcontext(connection))
    )
    monkeypatch.setattr(api, "_configured_embedder", lambda connection: None)
    offered = list(plugins)
    monkeypatch.setattr(dispatch, "_entry_points", lambda **kwargs: offered)


def boot_hub(store: Store) -> Hub:
    """Boot as the server does, without an embedder or boot-time writes."""
    from precis.dispatch import boot

    return boot(store=store, embedder=Mock(), boot_writes=False)


@contextmanager
def boot_copied(
    store: Store, connection: Any, *, enabled: str, plugins: Sequence[Any] = ()
) -> Iterator[Hub]:
    """A hub booted on a copied database that serves the kinds in ``enabled``.

    The ledger is seeded complete in the fixture transaction; the store's own
    pool is given back when the block ends.
    """
    with pytest.MonkeyPatch.context() as patch:
        prepare_boot(patch, store, connection, enabled=enabled, plugins=plugins)
        copied_ledger(connection)
        yield boot_hub(store)


def register_kind_types(
    connection: psycopg.Connection[Any], handler: type[ContentHandler]
) -> None:
    """Register a kind's record type, and its comment type, where missing."""
    types = registry_rows(connection)
    if handler.type not in types:
        register_type(connection, type=handler.type, code=handler.code)
    comment = handler.comment_type
    if comment is not None and comment not in types:
        register_type(connection, type=comment, code=f"{handler.code}c")


def old_handler(kind: str) -> type | None:
    """The old-layout handler class of ``kind``, or None for a brand-new kind."""
    from precis.mcpd import _inventory as inventory

    return inventory.handler_kinds().get(kind)


def unserved_reasons(kind: str) -> list[str]:
    """Report a declaration that the application has not mounted."""
    from precis.content import registry
    from precis.mcpd.kinds import KINDS

    if kind in registry.BUILTINS:
        return []
    reasons = []
    if old_handler(kind) is None:
        reasons.append("boot lists no old handler for it")
    if kind not in KINDS:
        reasons.append("precis.mcpd.kinds.KINDS holds no old wrapper for it")
    return reasons


def kind_state(kind: str) -> Literal["served", "declared"]:
    """``served`` when boot and the host route to the kind once the switch
    names it; ``declared`` when it is registered and nothing routes to it yet."""
    return "declared" if unserved_reasons(kind) else "served"


def legacy_handler(kind: str) -> type:
    """The old-layout handler class boot constructs for ``kind`` today."""
    legacy = old_handler(kind)
    assert legacy is not None, (
        f"{kind}: no old-layout handler; pass legacy= (boot lists kinds by their "
        "old handler until it reads the registry)"
    )
    return legacy


#: Puts one valid record of a kind on the connection it is given.
Seed = Callable[[psycopg.Connection[Any]], Record]


def _plain_seed(kind: str) -> Seed:
    def seed(connection: psycopg.Connection[Any]) -> Record:
        from precis.content import registry

        handler = registry.handler_class(kind)
        register_kind_types(connection, handler)
        return Content(connection, actor=ACTOR).put(
            handler.type, title=f"Plain {kind}", text=f"A plain {kind} record."
        )

    return seed


def seed_for(kind: str) -> Seed:
    """How to put one valid record of ``kind``: the kind's own seed, or a plain one.

    A kind whose records are not a plain titled text (required data, a state
    row that must exist first) says so in its own test module: a module-level
    ``seed(connection) -> Record`` in ``tests/test_content_<kind>.py``. The
    shared tests and :func:`check_core_kind` put records only through this,
    so such a kind edits no shared test. Without a ``seed`` there, the record
    is a titled text.
    """
    module = f"tests.test_content_{kind.replace('-', '_')}"
    try:
        own = getattr(importlib.import_module(module), "seed", None)
    except ModuleNotFoundError as error:
        if error.name != module:
            raise
        own = None
    if own is None:
        return _plain_seed(kind)

    def seed(connection: psycopg.Connection[Any]) -> Record:
        from precis.content import registry

        register_kind_types(connection, registry.handler_class(kind))
        record: Record = own(connection)
        return record

    return seed


def seed_words(record: Record) -> str:
    """A word of the record's own text that a search by words finds it by."""
    words = re.findall(r"[A-Za-z]{4,}", f"{record.title or ''} {record.text or ''}")
    assert words, f"{record.handle}: the seed has no word to search for"
    return max(words, key=len)


@contextmanager
def served_copied(
    kind: str,
    store: Store,
    connection: psycopg.Connection[Any],
    *,
    legacy: type | None = None,
) -> Iterator[tuple[PrecisRuntime, RecordingConnection]]:
    """Serve ``kind`` alone from a copied database, with the old layout closed.

    The old layout is closed before the boot, not after it: the old
    handler's constructor raises, every old Store door raises and the old
    tables are renamed away while the hub is built, so a read at boot fails
    like a read in a request. ``recording.statements`` holds every statement
    from the boot on; nothing is cleared. ``legacy`` is the old-layout handler
    class when boot does not list one for the kind; it is then offered as a
    handler entry point.
    """
    from precis.config import PrecisConfig
    from precis.content import registry
    from precis.runtime import PrecisRuntime
    from precis.store.revision_context import revision_context

    handler = registry.handler_class(kind)
    register_kind_types(connection, handler)
    plugins: list[Any] = []
    if legacy is not None:
        plugins.append(SimpleNamespace(name=kind, load=lambda: legacy))
    recording = RecordingConnection(connection)
    with pytest.MonkeyPatch.context() as patch:
        if legacy is not None:
            patch.setattr(
                legacy,
                "__init__",
                Mock(side_effect=AssertionError(f"old {kind} handler constructed")),
            )
        prepare_boot(patch, store, recording, enabled=kind, plugins=plugins)
        copied_ledger(connection)
        forbid_old_doors(store, patch)
        old_tables_renamed(connection)
        hub = boot_hub(store)
        assert hub.copied_database
        assert type(hub.handler_for(kind)) is handler, hub.loadabilities.get(kind)
        with revision_context(actor=ACTOR):
            yield PrecisRuntime(config=PrecisConfig(), hub=hub), recording


@contextmanager
def modules_on_path(
    package: ModuleType, directory: Path, modules: Mapping[str, str] | None = None
) -> Iterator[None]:
    """Put ``directory`` on a package's path for the block, as throwaway modules.

    ``modules`` maps a module name to its source and is written there first;
    a directory that already holds files (a generated wrapper) is used as it
    is. With ``precis.content.kinds`` this is how a test adds a kind: the
    registry finds the file. On exit the path, every module the directory
    supplied and the registry's cache are as before.
    """
    from precis.content import registry

    directory.mkdir(parents=True, exist_ok=True)
    for name, source in (modules or {}).items():
        (directory / f"{name}.py").write_text(source, encoding="utf-8")
    before = list(package.__path__)
    package.__path__.append(str(directory))
    importlib.invalidate_caches()
    registry.clear()
    try:
        yield
    finally:
        package.__path__[:] = before
        for path in directory.glob("*.py"):
            sys.modules.pop(f"{package.__name__}.{path.stem}", None)
        importlib.invalidate_caches()
        registry.clear()


def declared_arguments(handler: type[ContentHandler], verb: str) -> set[str]:
    """The arguments a kind's declarations give one door, read independently
    of the wrapper inventory so the parity check compares two derivations.

    The set is the door's keyword-only parameters plus what the kind's
    declarations add to that door.

    The contract of the handler hook: a classmethod
    ``ContentHandler.declared_arguments(verb)`` returns the ADDITIONS, the
    names the kind's declarations add to that door beyond its keyword-only
    parameters. Where the hook exists it replaces the three rules below and
    nothing else. The door's own parameters are always read from its
    signature here, so a hook that also repeats them gives the same set.

    Without the hook the additions are the data keys on put and edit, ``id``
    on put where the kind has comments, ``parent_id`` on put where it is
    placeable, ``reason`` on the shared tag door where it has comments
    (``precis.content._reason``), and ``offset`` on get for an open listing
    or a paged links view.
    """
    declared = {
        name
        for name, param in inspect.signature(getattr(handler, verb)).parameters.items()
        if param.kind is inspect.Parameter.KEYWORD_ONLY
    }
    own = getattr(handler, "declared_arguments", None)
    if own is not None:
        return declared | set(own(verb))
    if verb in ("put", "edit"):
        declared |= handler.data_keys
    if verb == "search":
        declared.add("sort")
        if handler.comment_type:
            declared.add("root")
        if handler.type == "memory":
            declared.add("sealed")
        if handler.type == "todo":
            declared.add("doable")
    if verb == "put" and handler.comment_type is not None:
        declared.add("id")
    if verb == "edit" and handler.type == "todo":
        declared.add("parent")
    if verb == "put" and handler.placeable:
        declared.add("parent_id")
    from precis.content.handler import ContentHandler as Shared

    if verb == "tag" and handler.comment_type is not None and handler.tag is Shared.tag:
        declared.add("reason")
    if verb == "get" and (handler.terminal_statuses or handler.page_links):
        declared.add("offset")
    return declared


def core_wrapper(kind: str) -> Any:
    """The generated wrapper module of a core kind."""
    return importlib.import_module(f"precis.mcpd.kinds.{kind.replace('-', '_')}_core")


def imported_modules(module: str) -> set[str]:
    """Every module name an imported module's source imports, at any depth.

    ``from precis import store`` counts as ``precis.store``: each imported
    name is also listed under the module it is imported from.
    """
    tree = ast.parse(inspect.getsource(sys.modules[module]))
    package = (
        module
        if hasattr(sys.modules[module], "__path__")
        else module.rpartition(".")[0]
    )
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = (
                    package.rsplit(".", node.level - 1)[0]
                    if node.level > 1
                    else package
                )
                base = f"{parent}.{base}" if base else parent
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names)
    return found


def check_declarations(kind: str, handler: type[ContentHandler]) -> None:
    """The class declares; it defines no door and imports nothing of the old store.

    The imports are read, not the text: a docstring may say ``precis.store``.
    Every module that defines a class the handler inherits from is read too,
    so a shared base cannot bring the old store in for the kinds on it.
    """
    from precis.content.handler import ContentHandler

    defined = sorted(set(DOORS) & vars(handler).keys())
    assert not defined, f"{kind}: the handler defines doors {defined}"
    modules = sorted(
        {cls.__module__ for cls in handler.__mro__ if issubclass(cls, ContentHandler)}
    )
    for module in modules:
        old = sorted(
            name
            for name in imported_modules(module)
            if name == "precis.store" or name.startswith("precis.store.")
        )
        assert not old, f"{kind}: {module} imports the old store: {old}"
    assert handler.spec.kind == kind
    assert not handler.spec.uses_legacy_content
    undeclared = sorted(handler.data_docs.keys() - handler.data_keys)
    assert not undeclared, f"{kind}: data_docs for keys not in data_keys: {undeclared}"


def check_wrapper(kind: str, handler: type[ContentHandler]) -> type:
    """Wrapper and handler agree, read from each side."""
    from typing import get_type_hints

    from mcp_dispatch.registry import Registry

    from precis.mcpd import _inventory as inventory
    from precis.testing.mcpd_wrapper import assert_wrapper_parity

    module = core_wrapper(kind)
    wrapper: type = module.WRAPPER
    assert_wrapper_parity(kind, wrapper, handler)
    package = Registry(builtin_skills=False).register(kind, wrapper)
    actions = dict(package.actions)
    if package.search:
        actions["search"] = package.search
    assert set(actions) == set(inventory.supported_verbs(handler))
    for verb, action in actions.items():
        args = inventory.argument_set(handler, verb)
        assert {p.name for p in action.params} == args.keys()
        assert list(action.doc.args) == [p.name for p in action.params]
        # Signatures govern shared arguments; declarations enable per-kind
        # data, comments and open listings through the strict catch-alls.
        assert args.keys() == declared_arguments(handler, verb), (kind, verb)
        hints = get_type_hints(action.fn)
        for name, arg in args.items():
            if name not in handler.door_choices(verb):
                assert hints[name] == arg.annotation, (kind, verb, name)
    assert module.RENAMES == module.EXCLUDED == {}
    return wrapper


def check_selection(kind: str, wrapper: type) -> None:
    """The host registers the core wrapper only while the switch names the kind.

    A kind the old wrapper table does not hold is not selected under either
    setting; that is asserted as its own state, not reported as a missing key.
    """
    from precis.content import registry
    from precis.mcpd.host import build_dispatch
    from precis.mcpd.kinds import KINDS, all_kinds

    if kind in registry.BUILTINS:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("precis.mcpd.kinds.plugin_kinds", dict)
            patch.setenv("PRECIS_CORE_KINDS", "")
            assert kind not in all_kinds()
            patch.setenv("PRECIS_CORE_KINDS", kind)
            assert all_kinds()[kind] is wrapper
            served = build_dispatch().registry.package(kind).actions["get"].fn
            assert served.__module__ == wrapper.__module__
        return
    if kind not in KINDS:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("precis.mcpd.kinds.plugin_kinds", dict)
            for enabled in ("", kind):
                patch.setenv("PRECIS_CORE_KINDS", enabled)
                assert kind not in all_kinds(), (
                    f"{kind}: the host selects a wrapper for a kind KINDS does not hold"
                )
        return
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("precis.mcpd.kinds.plugin_kinds", dict)
        for enabled in ("", kind):
            patch.setenv("PRECIS_CORE_KINDS", enabled)
            selected = all_kinds().get(kind)
            assert selected is not None, f"{kind}: the host has no wrapper for it"
            assert (selected is wrapper) is bool(enabled), (kind, enabled, selected)
            if not enabled:
                assert selected is KINDS[kind]
            served = build_dispatch().registry.package(kind).actions["get"].fn
            assert served.__module__ == selected.__module__
        assert KINDS[kind] is not wrapper


def check_construction(kind: str, handler: type[ContentHandler]) -> None:
    """Selecting the kind builds its core class: no connection, no old class."""
    from precis.dispatch import Hub, _construct_handler

    old = Mock()
    old.spec = handler.spec
    store = Mock()
    hub = Hub(store=store)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PRECIS_CORE_KINDS", kind)
        built = _construct_handler(old, hub=hub)
    old.assert_not_called()
    store.pool.connection.assert_not_called()
    assert type(built) is handler and built.hub is hub
    assert built._pool is store.pool


def check_core_kind(
    kind: str,
    store: Store,
    connection: psycopg.Connection[Any],
    *,
    expect: Literal["served", "declared"] = "served",
    seed: Seed | None = None,
    legacy: type | None = None,
) -> Literal["served", "declared"]:
    """Everything a core kind owes, in one call from its own test file.

    The handler is declarations only; its generated wrapper and it agree in
    both directions; construction checks out no connection and builds no old
    class. Then, by the kind's state (:func:`kind_state`), which is returned:

    ``served`` (a port of a kind boot and the host already list): the host
    selects the core wrapper only while the switch names the kind, and a
    copied database serves a record of the kind through the runtime with the
    old constructor poisoned, the old Store doors raising, the old tables
    renamed away and no statement naming one, from the boot on.

    ``declared`` (a brand-new kind): the host selects no wrapper for it and a
    copied boot with the switch naming it builds no handler and refuses a
    request for it. Nothing routes to such a kind until boot and the wrapper
    table read the registry.

    ``expect`` is the state the kind's lane believes it is in; the check
    fails, naming what is missing, when the kind is in the other one.
    ``seed`` puts the record that is read back; the default is the kind's own
    (:func:`seed_for`). ``legacy`` is as in :func:`served_copied`.
    Needs the ``store`` and ``content_db`` fixtures (a ``db`` test).
    """
    from precis.content import registry

    entry = registry.entries()[kind]
    handler = registry.handler_class(kind)
    assert (handler.spec.kind, handler.code) == (entry.kind, entry.code)
    missing = [] if legacy is not None else unserved_reasons(kind)
    state: Literal["served", "declared"] = "declared" if missing else "served"
    assert state == expect, f"{kind} is {state}, not {expect}: " + (
        "; ".join(missing)
        + ". Until boot and the wrapper table read the registry, only a "
        "port of a kind they already list is served; pass expect='declared' "
        "for a brand-new kind."
        if missing
        else "boot lists an old handler for it and KINDS holds its old wrapper."
    )
    check_declarations(kind, handler)
    wrapper = check_wrapper(kind, handler)
    check_selection(kind, wrapper)
    check_construction(kind, handler)
    if state == "declared":
        check_declared(kind, store, connection)
        return state
    with served_copied(kind, store, connection, legacy=legacy) as (runtime, recording):
        booted = len(recording.statements)
        # The seed is the test's own write, on the typed fixture connection;
        # the boot before it and the runtime call after it are recorded.
        row = (seed or seed_for(kind))(connection)
        assert row.type == handler.type, f"{kind}: the seed put a {row.type}"
        body, failed = runtime.dispatch_with_status("get", {"kind": kind, "id": row.id})
        assert not failed, body
        assert row.handle in body, body
        assert len(recording.statements) > booted, "the read sent no statement"
        assert_no_old_tables(recording.statements)
    return state


def check_declared(
    kind: str, store: Store, connection: psycopg.Connection[Any]
) -> None:
    """The state of a registered kind nothing routes to yet, asserted exactly.

    On a copied database whose switch names the kind: boot builds a handler
    for it only if it lists an old handler class for the kind, the boot reads
    no old table, and a request for a kind with no handler is refused.
    """
    from precis.config import PrecisConfig
    from precis.content import registry
    from precis.runtime import PrecisRuntime
    from precis.store.revision_context import revision_context

    reasons = unserved_reasons(kind)
    assert reasons, f"{kind} is served: boot and the host both list it"
    register_kind_types(connection, registry.handler_class(kind))
    recording = RecordingConnection(connection)
    with boot_copied(store, recording, enabled=kind) as hub:
        assert hub.copied_database
        assert_no_old_tables(recording.statements)
        if old_handler(kind) is not None:
            return
        assert hub.handler_for(kind) is None, f"{kind}: boot built a handler for it"
        assert kind not in hub.kinds
        runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
        with revision_context(actor=ACTOR):
            body, failed = runtime.dispatch_with_status("get", {"kind": kind, "id": 1})
        assert failed, f"{kind}: a request was answered with no handler: {body}"


def seed_copied(
    connection: psycopg.Connection[Any],
    ids: list[int],
    *,
    spawns: dict[int, datetime] | None = None,
    open_tags: dict[int, str] | None = None,
) -> None:
    """Stand-ins for a copied installation's leftovers, for one transaction.

    ``port.thing_source`` names the copied ids (a copied thing keeps its old
    id on core); ``public.ref_events`` holds each id's old ``schedule:spawn``
    events (the given time and one an hour earlier) and ``public.ref_tags``
    with ``public.tags`` an OPEN tag per id. The real ``ref_events`` is
    renamed away; the caller's rollback restores everything.
    """
    found = connection.execute("SELECT to_regclass('public.ref_events')").fetchone()
    if found != (None,):
        connection.execute(
            "ALTER TABLE public.ref_events RENAME TO ref_events_frozen_test"
        )
    connection.execute("CREATE SCHEMA IF NOT EXISTS port")
    connection.execute("CREATE TABLE port.thing_source (ref_id bigint PRIMARY KEY)")
    connection.execute(
        "CREATE TABLE public.ref_events (ref_id bigint, source text, event text, "
        "ts timestamptz)"
    )
    connection.execute(
        "CREATE TABLE public.tags (tag_id bigint, namespace text, value text)"
    )
    connection.execute("CREATE TABLE public.ref_tags (ref_id bigint, tag_id bigint)")
    for id in ids:
        connection.execute("INSERT INTO port.thing_source VALUES (%s)", (id,))
    for id, ts in (spawns or {}).items():
        for at in (ts - timedelta(hours=1), ts):
            connection.execute(
                "INSERT INTO public.ref_events VALUES (%s, 'schedule', 'spawn', %s)",
                (id, at),
            )
    for n, (id, value) in enumerate((open_tags or {}).items()):
        connection.execute(
            "INSERT INTO public.tags VALUES (%s, 'OPEN', %s)", (n, value)
        )
        connection.execute("INSERT INTO public.ref_tags VALUES (%s, %s)", (id, n))


def reset_derive_backlog(db: psycopg.Connection[Any]) -> None:
    """Isolate a scheduler test from unrelated work in the cloned template."""
    db.execute("DELETE FROM core.work")


def expire_claims(db: psycopg.Connection[Any]) -> None:
    db.execute(
        "UPDATE core.work SET state='claimed',lease_until=now()-interval '1 minute'"
    )
