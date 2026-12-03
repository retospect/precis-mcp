"""Exercise the identifiers prep backfill on the migrated Postgres schema."""

from pathlib import Path

import psycopg
import pytest

from precis.store import Store
from tests.conftest import _active_dsn

pytestmark = pytest.mark.db

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def test_backfill_uses_chunk_kind_for_empty_paper_title(store: Store) -> None:
    statement = (_SCRIPTS / "backfill-negative-order-chunks.sql").read_text(
        encoding="utf-8"
    )
    with store.atomic() as conn:
        conn.execute("INSERT INTO refs (ref_id, kind, title) VALUES (101, 'paper', '')")
        conn.execute(
            """
            INSERT INTO chunks (chunk_id, ref_id, ord, chunk_kind, text)
            VALUES (504, 101, -11, 'card_gen_abstract', 'Generated abstract')
            """
        )
        assert len(conn.execute(statement).fetchall()) == 1
        assert conn.execute(statement).fetchall() == []
        assert conn.execute(
            "SELECT title FROM refs WHERE handle = 'negative-order-504'"
        ).fetchone() == ("card gen abstract",)


def test_backfill_preserves_notes_and_generated_cards_without_removing_sources(
    store: Store,
) -> None:
    with store.atomic() as conn:
        for ref_id, title in [(101, "Public paper"), (102, "Private paper")]:
            conn.execute(
                "INSERT INTO refs (ref_id, kind, title) VALUES (%s, 'paper', %s)",
                (ref_id, title),
            )
        conn.execute(
            """
            WITH tag AS (
                INSERT INTO tags (namespace, value)
                VALUES ('OPEN', 'user_secret:example') RETURNING tag_id
            )
            INSERT INTO ref_tags (ref_id, tag_id) SELECT 102, tag_id FROM tag
            """
        )
        conn.execute(
            """
            INSERT INTO chunks (chunk_id, ref_id, ord, chunk_kind, text, meta, set_by)
            VALUES
                (501, 101, -10001, 'paper_note', 'Authored note',
                 '{"authored_by":"reader", "no_index":"true"}', 'agent'),
                (502, 101, -4, 'card_abstract', 'Publisher abstract', '{}', 'system'),
                (503, 101, -9, 'card_title', 'Public paper', '{}', 'system'),
                (504, 101, -11, 'card_gen_abstract', 'Generated abstract', '{}', 'system'),
                (505, 101, -1000, 'card_glossary', 'Glossary', '{}', 'system'),
                (506, 101, -1001, 'card_description', 'Description', '{}', 'system'),
                (507, 102, -10001, 'paper_note', 'Private text', '{}', 'agent')
            """
        )
        conn.execute(
            """
            INSERT INTO links (src_ref_id, dst_ref_id, dst_chunk_id, relation, set_by)
            VALUES (102, 101, 505, 'derived-from', 'system')
            """
        )
        statement = (_SCRIPTS / "backfill-negative-order-chunks.sql").read_text(
            encoding="utf-8"
        )
        assert len(conn.execute(statement).fetchall()) == 4
        assert conn.execute(
            "SELECT DISTINCT title FROM refs WHERE kind = 'derived'"
        ).fetchall() == [("Public paper",)]
        conn.execute(
            "UPDATE refs SET title = 'card gen abstract' WHERE handle = 'negative-order-504'"
        )
        conn.execute(
            "UPDATE refs SET title = 'Edited glossary' WHERE handle = 'negative-order-505'"
        )
        conn.execute(
            "UPDATE refs SET title = 'Revised public paper' WHERE ref_id = 101"
        )
        assert conn.execute(statement).fetchall() == []
        assert conn.execute(
            "SELECT handle, title FROM refs WHERE kind IN ('note', 'derived') ORDER BY handle"
        ).fetchall() == [
            ("negative-order-501", "Paper note"),
            ("negative-order-504", "Revised public paper"),
            ("negative-order-505", "Edited glossary"),
            ("negative-order-506", "Public paper"),
        ]
        repaired = conn.execute(
            "SELECT title, ctid::text FROM refs WHERE handle = 'negative-order-504'"
        ).fetchone()
        assert conn.execute(statement).fetchall() == []
        assert (
            conn.execute(
                "SELECT title, ctid::text FROM refs WHERE handle = 'negative-order-504'"
            ).fetchone()
            == repaired
        )
        rows = conn.execute(
            """
            SELECT r.kind, r.meta->>'text' AS body,
                   r.meta->'source_meta'->>'authored_by' AS author,
                   r.meta->>'source_ord' AS source_ord,
                   l.dst_ref_id, l.set_by, l.relation
            FROM refs r JOIN links l ON l.src_ref_id = r.ref_id
            WHERE r.kind IN ('note', 'derived')
            ORDER BY (r.meta->>'source_chunk_id')::bigint
            """
        ).fetchall()
        assert rows == [
            ("note", "Authored note", "reader", "-10001", 101, "agent", "derived-from"),
            (
                "derived",
                "Generated abstract",
                None,
                "-11",
                101,
                "system",
                "derived-from",
            ),
            ("derived", "Glossary", None, "-1000", 101, "system", "derived-from"),
            ("derived", "Description", None, "-1001", 101, "system", "derived-from"),
        ]
        assert conn.execute("SELECT count(*) AS n FROM chunks").fetchone() == (7,)
        assert conn.execute(
            "SELECT count(*) AS n FROM links WHERE dst_chunk_id = 505"
        ).fetchone() == (1,)

    audit = (_SCRIPTS / "audit-negative-order-chunks.sql").read_text(encoding="utf-8")
    with psycopg.connect(_active_dsn(), autocommit=True) as conn:
        result = conn.execute(audit)
        assert result.nextset()
        assert ("paper_note", 2, 0, "authored note") in result.fetchall()
        assert result.nextset()
        assert result.fetchall() == [(101, 502)]
        assert result.nextset()
        assert [row[1:] for row in result.fetchall()] == [
            (101, 505, "card_glossary", "target")
        ]
        assert result.nextset()
        assert result.fetchall() == [("paper_note", 1)]


def test_backfill_skips_update_when_placeholder_is_the_source_title(
    store: Store,
) -> None:
    statement = (_SCRIPTS / "backfill-negative-order-chunks.sql").read_text(
        encoding="utf-8"
    )
    with store.atomic() as conn:
        conn.execute(
            "INSERT INTO refs (ref_id, kind, title) VALUES (101, 'paper', 'card description')"
        )
        conn.execute(
            """
            INSERT INTO chunks (chunk_id, ref_id, ord, chunk_kind, text, set_by)
            VALUES (506, 101, -1001, 'card_description', 'Description', 'system')
            """
        )
        assert len(conn.execute(statement).fetchall()) == 1
        # A same-value UPDATE still creates a new Postgres tuple.
        select_version = (
            "SELECT title, ctid::text FROM refs WHERE handle = 'negative-order-506'"
        )
        staged = conn.execute(select_version).fetchone()
        assert staged is not None
        assert staged[0] == "card description"
        assert conn.execute(statement).fetchall() == []
        assert conn.execute(select_version).fetchone() == staged
