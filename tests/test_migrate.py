"""Migration runner tests.

Each test gets an ephemeral postgres database via the `fresh_db`
fixture; the migration runner applies all bundled migrations against
it and we verify schema + seed contents."""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

import precis.store.migrate as migrate
import precis.utils.db_retry as db_retry
from precis.store import MigrationLockContention, Migrator
from tests.conftest import (
    MIGRATIONS_DIR,
    PG_TEST_DSN,
    _drop_all_public_objects,
    _dsn_with_db,
    _pg_available,
)


def _fetch(dsn: str, sql: str) -> list[dict]:
    """Connect, run sql, return rows as dicts."""
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        return conn.execute(sql).fetchall()


def test_apply_creates_all_tables(fresh_db: str) -> None:
    migrator = Migrator(fresh_db, MIGRATIONS_DIR)
    applied = migrator.apply_all()
    # Initial migration must be first; everything that follows
    # extends it. ``applied`` is a list of ``(plugin, version)``
    # tuples post-0023; every entry here lives under the built-in
    # ``precis`` plugin.
    assert applied[0] == ("precis", "0001_initial")
    assert all(p == "precis" for p, _ in applied)
    assert all(v[:4].isdigit() and v[4] == "_" for _, v in applied)

    rows = _fetch(
        fresh_db,
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
        "ORDER BY tablename",
    )
    names = {r["tablename"] for r in rows}

    # v2 schema. v1 tables (blocks/corpuses/density_levels/
    # flag_names/ref_closed_tags/ref_flags/ref_open_tags/system/
    # tag_prefixes) were folded or removed during the v2 redesign;
    # see the acatome merge + storage-v2.md.
    expected = {
        "_migrations",
        "actors",
        "cache_state",
        "chunks",
        "chunk_embeddings",
        "chunk_summaries",
        "chunk_tags",
        "kinds",
        "links",
        "providers",
        "ref_identifiers",
        "ref_tags",
        "refs",
        "relations",
        "tags",
    }
    assert expected.issubset(names), f"missing tables: {expected - names}"


def test_identifier_alias_ddl_can_be_reapplied(fresh_db: str) -> None:
    # gr836218: the reapply must leave the identifier-alias schema fully
    # present and enforced, not merely not-error — the tables, the
    # refs.code column, both indexes, and the CHECK/unique/FK constraints
    # all still bite after the second run.
    Migrator(fresh_db, MIGRATIONS_DIR).apply_all()
    migrations = list(
        MIGRATIONS_DIR.glob("[0-9][0-9][0-9][0-9]_identifier_aliases.sql")
    )
    assert len(migrations) == 1, (
        f"Expected one identifier aliases migration, found {migrations}"
    )
    (migration,) = migrations
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        conn.execute(migration.read_text(encoding="utf-8"))

    tables = {
        r["tablename"]
        for r in _fetch(
            fresh_db,
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
            "AND tablename IN ('identifier_schemes', 'ref_aliases')",
        )
    }
    assert tables == {"identifier_schemes", "ref_aliases"}
    code_column = _fetch(
        fresh_db,
        "SELECT data_type FROM information_schema.columns "
        "WHERE table_name = 'refs' AND column_name = 'code'",
    )
    assert code_column == [{"data_type": "text"}]
    indexes = {
        r["name"]: r
        for r in _fetch(
            fresh_db,
            "SELECT c.relname AS name, i.indisunique, i.indisvalid, "
            "pg_get_expr(i.indpred, i.indrelid) AS predicate FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relname IN ('ref_aliases_ref_id_idx', 'refs_code_uidx')",
        )
    }
    assert set(indexes) == {"ref_aliases_ref_id_idx", "refs_code_uidx"}
    assert all(r["indisvalid"] for r in indexes.values())
    assert not indexes["ref_aliases_ref_id_idx"]["indisunique"]
    assert indexes["refs_code_uidx"]["indisunique"]
    # The partial predicate is what lets NULL codes coexist below. Pin it
    # exactly: `code IS NOT NULL` puts every non-NULL code under the unique
    # index, which the single `pa1` duplicate check below cannot establish
    # (a narrower predicate would still reject that one duplicate).
    assert indexes["refs_code_uidx"]["predicate"] in (
        "(code IS NOT NULL)",
        "code IS NOT NULL",
    )

    with psycopg.connect(fresh_db, autocommit=True) as conn:
        conn.execute("INSERT INTO identifier_schemes (scheme) VALUES ('doi')")
        row = conn.execute(
            "INSERT INTO refs (kind, title, code) "
            "VALUES ('paper', 'A', 'pa1') RETURNING ref_id"
        ).fetchone()
        assert row is not None
        ref_a = row[0]
        # Multiple NULL codes coexist under the partial unique index.
        row = conn.execute(
            "INSERT INTO refs (kind, title, code) "
            "VALUES ('paper', 'B', NULL) RETURNING ref_id"
        ).fetchone()
        assert row is not None
        ref_b = row[0]
        conn.execute("INSERT INTO refs (kind, title, code) VALUES ('paper', 'C', NULL)")
        conn.execute(
            "INSERT INTO ref_aliases (scheme, value, ref_id) "
            "VALUES ('doi', '10.1/a', %s)",
            (ref_a,),
        )
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(
                "INSERT INTO ref_aliases (scheme, value, ref_id) "
                "VALUES ('doi', '10.1/a', %s)",
                (ref_b,),
            )
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(
                "INSERT INTO refs (kind, title, code) VALUES ('paper', 'D', 'pa1')"
            )
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO ref_aliases (scheme, value, ref_id) "
                "VALUES ('doi', '', %s)",
                (ref_b,),
            )
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO ref_aliases (scheme, value, ref_id) "
                "VALUES ('doi', '10.1/padded ', %s)",
                (ref_b,),
            )
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO refs (kind, title, code) VALUES ('paper', 'E', ' pa1')"
            )
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            conn.execute(
                "INSERT INTO ref_aliases (scheme, value, ref_id) "
                "VALUES ('unregistered', '10.1/x', %s)",
                (ref_b,),
            )


def test_llm_call_log_hash_indexes_and_foreign_keys_kept(fresh_db: str) -> None:
    # gr482932: 0200 dropped both indexes on an idx_scan=0 reading, but the
    # orphan-blob sweep's OR'd anti-join was unsargable and the llm_blob-delete
    # RI probes never ran — both real consumers. 0208 restores them beside the
    # split-NOT-EXISTS gc(); this pins "indexes present, FKs intact".
    Migrator(fresh_db, MIGRATIONS_DIR).apply_all()
    indexes = _fetch(
        fresh_db,
        "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' "
        "AND indexname IN ('llm_call_log_request_hash_idx', "
        "'llm_call_log_response_hash_idx')",
    )
    assert {row["indexname"] for row in indexes} == {
        "llm_call_log_request_hash_idx",
        "llm_call_log_response_hash_idx",
    }
    foreign_keys = _fetch(
        fresh_db,
        "SELECT conname FROM pg_constraint "
        "WHERE conrelid = 'public.llm_call_log'::regclass AND contype = 'f'",
    )
    assert {
        "llm_call_log_request_hash_fkey",
        "llm_call_log_response_hash_fkey",
    }.issubset({row["conname"] for row in foreign_keys})


def test_refs_title_tsv_gin_index(fresh_db: str) -> None:
    # gr514956: v2 dropped refs.title_tsv, so every title lexical leg
    # recomputes to_tsvector over title_plain_sql per row — the
    # empty-search title pointer cost ~1.6 s on prod and ran capped at
    # 250 ms. 0255 adds a GIN index on that exact expression. The
    # EXPLAIN pins the match: if title_plain_sql's emitted text ever
    # changes the index stops matching the query and the planner falls
    # back to a seq scan (seq + plain index scans disabled, so the GIN
    # bitmap path is the only plan the expression can produce even on
    # an empty table). The bare @@ predicate also bars the partial
    # btrees — they have no index qual to offer, so only an expression
    # match can produce any index path.
    Migrator(fresh_db, MIGRATIONS_DIR).apply_all()
    rows = _fetch(
        fresh_db,
        "SELECT i.indisvalid FROM pg_index i "
        "JOIN pg_class c ON c.oid = i.indexrelid "
        "WHERE c.relname = 'refs_title_tsv_gin_idx'",
    )
    assert rows and rows[0]["indisvalid"]

    from precis.utils.title_views import title_plain_sql

    expr = "to_tsvector('english', " + title_plain_sql("r.title") + ")"
    with psycopg.connect(fresh_db) as conn:
        conn.execute("SET enable_seqscan = off")
        conn.execute("SET enable_indexscan = off")
        plan = "\n".join(
            r[0]
            for r in conn.execute(
                "EXPLAIN SELECT r.ref_id FROM refs r, "
                "websearch_to_tsquery('english', 'x') qq(qq) "
                f"WHERE {expr} @@ qq.qq"
            ).fetchall()
        )
    assert "refs_title_tsv_gin_idx" in plan


def test_worker_logs_ts_index(fresh_db: str) -> None:
    # gr573439: every worker_logs index led with host/pass/level or was
    # partial on `payload ? 'handler'`, so the bare-ts reads (retention GC,
    # nursery host_alive, status host rollup, /logs) seq-scanned the table.
    # 0315 adds a plain, valid, non-partial b-tree on (ts).
    Migrator(fresh_db, MIGRATIONS_DIR).apply_all()
    rows = _fetch(
        fresh_db,
        "SELECT i.indisvalid, i.indpred IS NULL AS whole, "
        "pg_get_indexdef(i.indexrelid) AS def FROM pg_index i "
        "JOIN pg_class c ON c.oid = i.indexrelid "
        "WHERE c.relname = 'worker_logs_ts_idx'",
    )
    assert rows, "worker_logs_ts_idx missing"
    assert rows[0]["indisvalid"] and rows[0]["whole"]
    assert rows[0]["def"].endswith("USING btree (ts)")


def test_seeds_populated(fresh_db: str) -> None:
    Migrator(fresh_db, MIGRATIONS_DIR).apply_all()
    actors = {r["slug"] for r in _fetch(fresh_db, "SELECT slug FROM actors")}
    kinds = {r["slug"] for r in _fetch(fresh_db, "SELECT slug FROM kinds")}
    relations = {r["slug"] for r in _fetch(fresh_db, "SELECT slug FROM relations")}

    # v2 unified the legacy tag_prefixes / flag_names / density_levels
    # vocabularies into the canonical ``tags`` table (namespace +
    # value); they're no longer separate tables. The remaining
    # vocab-table seed checks (actors / kinds / relations) still
    # apply.
    assert {"agent", "user", "system"}.issubset(actors)
    assert {"paper", "memory", "todo", "anki", "web", "youtube"}.issubset(kinds)
    assert {"related-to", "blocks", "contradicts"}.issubset(relations)
    # Acquisition-mode findings / migration 0105 — links.relation FKs
    # to relations(slug), so a fresh DB must seed this alongside the rest
    # (taproot evidence relations's `establishes` precedent — the trap this AC guards).
    assert "awaits-evidence" in relations


def test_extensions_installed(fresh_db: str) -> None:
    Migrator(fresh_db, MIGRATIONS_DIR).apply_all()
    rows = _fetch(fresh_db, "SELECT extname FROM pg_extension ORDER BY extname")
    names = {r["extname"] for r in rows}
    assert "vector" in names
    assert "pg_trgm" in names


def test_system_singleton_seeded(fresh_db: str) -> None:
    """v2 replaced the ``system`` key/value table with two surfaces:

    - ``app_state`` (migration 0003) — small KV for boot-time bookkeeping.
    - ``embedders.dim`` — the embedding dim now lives on the embedder
      registry row, where it belongs.

    The assertion shifted accordingly.
    """
    Migrator(fresh_db, MIGRATIONS_DIR).apply_all()
    rows = _fetch(
        fresh_db,
        "SELECT name, dim FROM embedders WHERE is_default = TRUE",
    )
    assert len(rows) == 1
    assert rows[0]["name"] == "bge-m3"
    assert rows[0]["dim"] == 1024


def test_apply_is_idempotent(fresh_db: str) -> None:
    migrator = Migrator(fresh_db, MIGRATIONS_DIR)
    first = migrator.apply_all()
    second = migrator.apply_all()
    assert first[0] == ("precis", "0001_initial")
    assert len(first) >= 1
    assert second == [], "second run must be a no-op"


def test_applied_versions(fresh_db: str) -> None:
    migrator = Migrator(fresh_db, MIGRATIONS_DIR)
    assert migrator.applied_versions() == []
    pending_before = migrator.pending()
    assert pending_before[0] == ("precis", "0001_initial")
    assert len(pending_before) >= 1

    migrator.apply_all()
    applied = migrator.applied_versions()
    # Sorted ``applied`` matches the source-order ``pending_before``
    # when there's only one plugin (precis) and the filenames sort
    # in the same order they apply.
    assert applied == sorted(pending_before)
    assert migrator.pending() == []


def test_migrations_plugin_column_populated(fresh_db: str) -> None:
    """After 0023 applies every row in ``_migrations`` carries the
    ``plugin`` column, defaulting to ``'precis'`` for built-ins.

    Guards against a future refactor that forgets to populate the
    column for the precis plugin itself.
    """
    Migrator(fresh_db, MIGRATIONS_DIR).apply_all()
    rows = _fetch(
        fresh_db,
        "SELECT plugin, version FROM _migrations ORDER BY plugin, version",
    )
    assert rows, "_migrations should be non-empty after apply"
    assert all(r["plugin"] == "precis" for r in rows), (
        "every built-in migration must record plugin='precis'"
    )


def test_checksum_drift_refuses(
    fresh_db: str,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a sealed migration's content changes, the runner refuses to run."""
    # Stage 1: apply against a snapshot of migrations
    snapshot_dir = tmp_path / "migrations"
    snapshot_dir.mkdir()
    (snapshot_dir / "0001_initial.sql").write_text(
        (MIGRATIONS_DIR / "0001_initial.sql").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    Migrator(fresh_db, snapshot_dir).apply_all()

    # Stage 2: mutate the file and try to apply again
    (snapshot_dir / "0001_initial.sql").write_text(
        "-- mutated content\nSELECT 1;\n", encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        Migrator(fresh_db, snapshot_dir).apply_all()


def test_checksum_drift_rebuilds(
    fresh_db: str,
    tmp_path,
) -> None:
    """rebuild_on_checksum_mismatch replays from scratch instead of refusing.

    The disposable-test-DB escape hatch (gr479991): a redrafted migration
    drops every user object and replays the chain, restamping the ledger
    with the new checksum — the in-DB equivalent of recreating the
    test-db container.
    """
    snapshot_dir = tmp_path / "migrations"
    snapshot_dir.mkdir()
    original = (MIGRATIONS_DIR / "0001_initial.sql").read_text(encoding="utf-8")
    (snapshot_dir / "0001_initial.sql").write_text(original, encoding="utf-8")
    Migrator(fresh_db, snapshot_dir).apply_all()

    # Objects no migration owns — the rebuild must remove them. The
    # overloaded function also pins that the drop uses each proc's
    # identity signature: a bare-name DROP FUNCTION is AmbiguousFunction
    # under overloads (file_gripe_readonly carries two since 0244).
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        conn.execute("CREATE TABLE stale_junk (x int)")
        conn.execute(
            "CREATE FUNCTION stale_fn(x int) RETURNS int LANGUAGE SQL AS 'SELECT 1'"
        )
        conn.execute(
            "CREATE FUNCTION stale_fn(x text) RETURNS int LANGUAGE SQL AS 'SELECT 2'"
        )

    # Mutate the sealed file (a "redrafted draft"): same version, new bytes.
    mutated = original + "\nCREATE TABLE public.drift_marker (x int);\n"
    (snapshot_dir / "0001_initial.sql").write_text(mutated, encoding="utf-8")

    # Strict callers still refuse.
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        Migrator(fresh_db, snapshot_dir).apply_all()

    # The disposable-DB path drops and replays.
    applied = Migrator(fresh_db, snapshot_dir).apply_all(
        rebuild_on_checksum_mismatch=True
    )
    assert applied == [("precis", "0001_initial")]
    tables = {
        r["tablename"]
        for r in _fetch(
            fresh_db,
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'",
        )
    }
    assert "drift_marker" in tables  # the mutated file ran
    assert "chunks" in tables  # the replayed chain is intact
    assert "stale_junk" not in tables  # the drop actually ran
    stale_fns = _fetch(
        fresh_db,
        "SELECT proname FROM pg_proc p JOIN pg_namespace n "
        "ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'public' AND p.proname = 'stale_fn'",
    )
    assert stale_fns == []  # both overloads dropped
    ledger = _fetch(fresh_db, "SELECT version, checksum FROM _migrations")
    assert ledger == [
        {
            "version": "0001_initial",
            "checksum": hashlib.sha256(mutated.encode("utf-8")).hexdigest(),
        }
    ]


def test_renumbered_draft_rebuilds(
    fresh_db: str,
    tmp_path,
) -> None:
    """A renumbered draft's orphan ledger row triggers the same rebuild.

    Renumbering leaves an applied ``(plugin, version)`` no file
    provides. Strict mode tolerates it — archived migrations leave the
    same orphans in real ledgers — but the test-DB rebuild treats it
    as drift and replays (gr479991).
    """
    snapshot_dir = tmp_path / "migrations"
    snapshot_dir.mkdir()
    (snapshot_dir / "0001_initial.sql").write_text(
        (MIGRATIONS_DIR / "0001_initial.sql").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (snapshot_dir / "9000_draft.sql").write_text(
        "CREATE TABLE public.draft_tbl (x int);\n", encoding="utf-8"
    )
    Migrator(fresh_db, snapshot_dir).apply_all()

    # Renumber the draft; idempotent SQL so the new version can apply
    # over the already-built table.
    (snapshot_dir / "9000_draft.sql").unlink()
    (snapshot_dir / "9001_draft.sql").write_text(
        "CREATE TABLE IF NOT EXISTS public.draft_tbl (x int);\n", encoding="utf-8"
    )
    applied = Migrator(fresh_db, snapshot_dir).apply_all()
    assert applied == [("precis", "9001_draft")]
    versions = {
        r["version"] for r in _fetch(fresh_db, "SELECT version FROM _migrations")
    }
    assert versions == {"0001_initial", "9000_draft", "9001_draft"}

    applied = Migrator(fresh_db, snapshot_dir).apply_all(
        rebuild_on_checksum_mismatch=True
    )
    assert applied == [("precis", "0001_initial"), ("precis", "9001_draft")]
    versions = {
        r["version"] for r in _fetch(fresh_db, "SELECT version FROM _migrations")
    }
    assert versions == {"0001_initial", "9001_draft"}
    tables = {
        r["tablename"]
        for r in _fetch(
            fresh_db,
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'",
        )
    }
    assert "draft_tbl" in tables


def test_rebuild_and_drop_refuse_non_test_database(tmp_path) -> None:
    """gr517938: the destructive paths refuse a database not named
    ``precis_test*`` — a PRECIS_TEST_PG_URL pointed at a real database
    must fail before the first drop, not after it."""
    if not _pg_available():
        pytest.skip(f"postgres unreachable at {PG_TEST_DSN}")
    scratch = f"notprecis_rebuild_guard_{uuid.uuid4().hex[:8]}"
    admin_dsn = _dsn_with_db(PG_TEST_DSN, "postgres")
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(scratch)))
    scratch_dsn = _dsn_with_db(PG_TEST_DSN, scratch)
    try:
        snapshot_dir = tmp_path / "migrations"
        snapshot_dir.mkdir()
        (snapshot_dir / "0001_initial.sql").write_text(
            (MIGRATIONS_DIR / "0001_initial.sql").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        # The flag alone refuses — the check runs at connect, before any
        # drift detection, migration apply or drop.
        with pytest.raises(RuntimeError, match="precis_test"):
            Migrator(scratch_dsn, snapshot_dir).apply_all(
                rebuild_on_checksum_mismatch=True
            )
        # The conftest drop helper holds the same line.
        with pytest.raises(RuntimeError, match="precis_test"):
            _drop_all_public_objects(scratch_dsn)
        # Nothing ran: the scratch DB is still empty of user objects.
        assert (
            _fetch(
                scratch_dsn,
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'",
            )
            == []
        )
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    sql.Identifier(scratch)
                )
            )


# ── bounded lock-contention retry (gr511981) ───────────────────────────


def _lock_probe_db(fresh_db: str) -> None:
    """The lock-contention target table (ledger comes from the file)."""
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        conn.execute("CREATE TABLE public.lock_target (x int)")


def _lock_probe_migration(tmp_path: Path) -> Path:
    """One stub migration: builds the ledger, then takes the hot lock.

    The ledger table lives in the file (pre-0023 shape) rather than the
    fixture — a committed-but-empty ``_migrations`` outside the apply
    transaction would tell the next ``apply_all`` every file is pending
    while 0001 then trips on the table it created.
    """
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / "9999_lock_probe.sql").write_text(
        "CREATE TABLE IF NOT EXISTS public._migrations "
        "(version text PRIMARY KEY, checksum text NOT NULL);\n"
        "SET LOCAL lock_timeout = '300ms';\n"
        "LOCK TABLE public.lock_target IN ACCESS EXCLUSIVE MODE;\n"
        "ALTER TABLE public.lock_target ADD COLUMN probed int;\n",
        encoding="utf-8",
    )
    return mig_dir


def test_lock_contention_cleared_on_retry_succeeds(
    fresh_db: str,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lock wait that clears by the next attempt applies the file.

    The holder keeps ACCESS SHARE (what an ordinary agent_rw reader
    holds against an ACCESS EXCLUSIVE grab); the runner's backoff sleep
    is the test's release trigger — exactly one retry, then the whole
    file replays in a fresh transaction.
    """
    mig_dir = _lock_probe_migration(tmp_path)
    _lock_probe_db(fresh_db)
    holder = psycopg.connect(fresh_db)
    try:
        holder.execute("LOCK TABLE public.lock_target IN ACCESS SHARE MODE")
        sleeps: list[float] = []

        def _release_on_backoff(delay: float) -> None:
            sleeps.append(delay)
            holder.rollback()

        monkeypatch.setattr(db_retry.time, "sleep", _release_on_backoff)
        assert Migrator(fresh_db, mig_dir).apply_all() == [
            ("precis", "9999_lock_probe")
        ]
        assert len(sleeps) == 1  # failed once; the second attempt applied
    finally:
        holder.close()
    cols = {
        r["column_name"]
        for r in _fetch(
            fresh_db,
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'lock_target'",
        )
    }
    assert cols == {"x", "probed"}  # the replay ran the whole file


def test_lock_contention_never_clearing_fails_naming_the_lock(
    fresh_db: str,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sustained contention spends the attempts, then fails loudly.

    The message names the contended lock and whoever holds it — the
    deploy log itself carries the diagnosis.
    """
    mig_dir = _lock_probe_migration(tmp_path)
    _lock_probe_db(fresh_db)
    holder = psycopg.connect(fresh_db)
    try:
        holder.execute("LOCK TABLE public.lock_target IN ACCESS SHARE MODE")
        monkeypatch.setattr(db_retry.time, "sleep", lambda _s: None)
        with pytest.raises(MigrationLockContention, match="lock_target") as excinfo:
            Migrator(fresh_db, mig_dir).apply_all()
        # The file's own SET LOCAL lock_timeout overrode the 30 s default,
        # so the message quotes the bound that actually fired.
        assert "300ms" in str(excinfo.value)
    finally:
        holder.close()
    # The failed attempts all rolled back: nothing applied, nothing recorded.
    assert Migrator(fresh_db, mig_dir).pending() == [("precis", "9999_lock_probe")]
    assert "probed" not in {
        r["column_name"]
        for r in _fetch(
            fresh_db,
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'lock_target'",
        )
    }


def test_non_lock_error_is_not_retried(
    fresh_db: str,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real bug fails on the first attempt — retry is lock-errors only.

    A syntax error means the file is wrong, not contended; replaying it
    would burn the whole retry budget for nothing, so it must propagate
    after exactly one attempt.
    """
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / "9999_broken.sql").write_text("SELEC 1;\n", encoding="utf-8")
    attempts = 0
    real_apply_once = migrate._apply_file_once

    def _counted(conn, f, has_plugin_col):
        nonlocal attempts
        attempts += 1
        return real_apply_once(conn, f, has_plugin_col)

    monkeypatch.setattr(migrate, "_apply_file_once", _counted)
    with pytest.raises(psycopg.errors.SyntaxError):
        Migrator(fresh_db, mig_dir).apply_all()
    assert attempts == 1
