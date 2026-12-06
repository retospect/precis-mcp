"""Blob identity, owner attachment and hash changes during the copy."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.test_port_copy import (
    _connect,
    _rows,
    _run,
    _snapshot,
    copy_database,  # noqa: F401
    old_database,  # noqa: F401
)

pytestmark = pytest.mark.db


@pytest.fixture
def blob_database(old_database: str) -> Iterator[str]:  # noqa: F811
    with _connect(old_database) as connection:
        connection.execute(
            "INSERT INTO chunk_blobs(chunk_id, bytes, mime, sha256, size_bytes, width, height) "
            "SELECT id, convert_to('shared image bytes', 'UTF8'), 'image/png', "
            "encode(sha256(convert_to('shared image bytes', 'UTF8')), 'hex'), "
            "octet_length(convert_to('shared image bytes', 'UTF8')), 24, 16 FROM unnest(ARRAY[200, 208]) id"
        )
        connection.execute(
            "INSERT INTO chunk_blobs(chunk_id, bytes, mime, sha256, size_bytes) "
            "SELECT 916, convert_to('field bytes', 'UTF8'), 'application/octet-stream', "
            "encode(sha256(convert_to('field bytes', 'UTF8')), 'hex'), 11"
        )
        connection.execute(
            "INSERT INTO pdfs(pdf_sha256, content_hash, page_count, size_bytes, storage_path) "
            "VALUES (repeat('a',64), repeat('b',64), 8, 1024, 'corpus/paper.pdf')"
        )
        connection.execute(
            "UPDATE refs SET pdf_sha256 = repeat('a',64) WHERE ref_id = 1100"
        )
        connection.execute(
            "INSERT INTO pdf_locations(pdf_sha256, host, path) VALUES (repeat('a',64), 'maple', 'archive/paper.pdf')"
        )
    yield old_database


def test_an_image_keeps_its_bytes_media_and_dimensions_on_its_piece(
    blob_database: str,
) -> None:
    _run(blob_database)
    row = _rows(
        blob_database,
        "SELECT b.bytes, b.media, b.size, r.data FROM core.record r JOIN core.blob b ON b.hash = r.blob WHERE r.id = 200",
    )[0]
    assert bytes(row["bytes"]) == b"shared image bytes"
    assert row["media"] == "image/png"
    assert row["size"] == 18
    assert row["data"]["width"] == 24
    assert row["data"]["height"] == 16
    assert row["data"]["custom"] == "kept"


def test_two_owners_of_the_same_bytes_share_one_blob(blob_database: str) -> None:
    _run(blob_database)
    assert _rows(
        blob_database,
        "SELECT count(DISTINCT blob) AS blobs FROM core.record WHERE id IN (200, 208)",
    ) == [{"blobs": 1}]
    assert _rows(
        blob_database,
        "SELECT count(*) AS blobs FROM core.blob WHERE media = 'image/png'",
    ) == [{"blobs": 1}]


def test_a_pdf_keeps_an_external_path_on_its_paper_without_reading_the_file(
    blob_database: str,
) -> None:
    _run(blob_database)
    assert _rows(
        blob_database,
        "SELECT b.path, b.bytes, b.size, b.media FROM core.record r JOIN core.blob b ON b.hash = r.blob WHERE r.id = 1100",
    ) == [
        {
            "path": "corpus/paper.pdf",
            "bytes": None,
            "size": 1024,
            "media": "application/pdf",
        }
    ]


def test_a_pdf_location_supplies_the_path_when_the_canonical_path_is_empty(
    blob_database: str,
) -> None:
    with _connect(blob_database) as connection:
        connection.execute("UPDATE pdfs SET storage_path = ''")
    _run(blob_database)
    assert _rows(
        blob_database, "SELECT path FROM core.blob WHERE media = 'application/pdf'"
    ) == [{"path": "archive/paper.pdf"}]


def test_an_se_field_piece_keeps_its_binary_payload(blob_database: str) -> None:
    _run(blob_database)
    row = _rows(
        blob_database,
        "SELECT r.type, r.root, b.bytes FROM core.record r JOIN core.blob b ON b.hash = r.blob WHERE r.id = 916",
    )[0]
    assert (row["type"], row["root"], bytes(row["bytes"])) == (
        "field",
        911,
        b"field bytes",
    )


def test_a_saved_ref_pdf_is_not_attached_and_the_current_pdf_stays(
    blob_database: str,
) -> None:
    with _connect(blob_database) as connection:
        connection.execute(
            "INSERT INTO pdfs(pdf_sha256, content_hash, page_count, size_bytes, storage_path) "
            "VALUES (repeat('c',64), repeat('d',64), 4, 512, 'corpus/earlier.pdf')"
        )
        connection.execute(
            "INSERT INTO revisions(target_kind, target_id, event, actor, reason, prev_state) "
            "SELECT 'ref', ref_id, 'edited', 'fixture-author', 'Earlier PDF', "
            "to_jsonb(r) || jsonb_build_object('pdf_sha256', repeat('c',64), 'title', 'Earlier paper') "
            "FROM refs r WHERE ref_id = 1100"
        )
    before = _snapshot(blob_database)
    _run(blob_database)
    assert _snapshot(blob_database) == before
    assert not _rows(
        blob_database,
        "SELECT id FROM core.record WHERE version OR title = 'Earlier paper'",
    )
    assert not _rows(
        blob_database,
        "SELECT r.id FROM core.record r JOIN core.blob b ON b.hash = r.blob "
        "WHERE b.path = 'corpus/earlier.pdf'",
    )
    assert _rows(
        blob_database,
        "SELECT b.path, r.version FROM core.record r JOIN core.blob b ON b.hash = r.blob WHERE r.id = 1100",
    ) == [{"path": "corpus/paper.pdf", "version": False}]


@pytest.mark.parametrize("include_survivor_blob", [False, True])
def test_aliased_piece_blobs_never_attach_to_the_survivor(
    blob_database: str,
    capsys: pytest.CaptureFixture[str],
    include_survivor_blob: bool,
) -> None:
    with _connect(blob_database) as connection:
        if not include_survivor_blob:
            connection.execute("DELETE FROM chunk_blobs WHERE chunk_id = 200")
        connection.execute(
            "INSERT INTO chunk_blobs(chunk_id, bytes, mime, sha256, size_bytes, width, height) "
            "SELECT chunk_id, convert_to(text, 'UTF8'), 'image/png', "
            "encode(sha256(convert_to(text, 'UTF8')), 'hex'), "
            "octet_length(convert_to(text, 'UTF8')), 99, 88 "
            "FROM chunks WHERE chunk_id IN (211, 212)"
        )
    before = _snapshot(blob_database)
    _run(blob_database)
    assert _snapshot(blob_database) == before
    assert _rows(
        blob_database,
        "SELECT old_id, new_id, destination FROM port.piece WHERE old_id IN (211, 212) ORDER BY old_id",
    ) == [
        {"old_id": old_id, "new_id": 200, "destination": "alias"}
        for old_id in (211, 212)
    ]
    assert _rows(
        blob_database,
        "SELECT b.bytes, r.version FROM core.record r LEFT JOIN core.blob b ON b.hash = r.blob WHERE r.id = 200",
    ) == [
        {
            "bytes": b"shared image bytes" if include_survivor_blob else None,
            "version": False,
        }
    ]
    assert not _rows(
        blob_database,
        "SELECT id FROM core.record WHERE version OR id IN (211, 212) "
        "OR data->>'width' = '99' OR data->>'height' = '88'",
    )
    assert not _rows(
        blob_database,
        "SELECT hash FROM core.blob WHERE bytes IN (convert_to('Old paragraph', 'UTF8'), "
        "convert_to('Middle paragraph', 'UTF8'))",
    )
    assert "07 omitted blobs paper: 2" in capsys.readouterr().out


def test_two_different_blobs_cannot_be_silently_discarded_when_bodies_fold(
    blob_database: str,
) -> None:
    from precis.port.runner import PortError

    with _connect(blob_database) as connection:
        connection.execute(
            "INSERT INTO chunks(chunk_id, ref_id, ord, chunk_kind, text) "
            "VALUES (1200, 1101, 1, 'memory_body', 'Additional body')"
        )
        connection.execute(
            "INSERT INTO chunk_blobs(chunk_id, bytes, mime, sha256, size_bytes) "
            "SELECT chunk_id, convert_to(text, 'UTF8'), 'application/octet-stream', "
            "encode(sha256(convert_to(text, 'UTF8')), 'hex'), octet_length(convert_to(text, 'UTF8')) "
            "FROM chunks WHERE chunk_id IN (202, 1200)"
        )
    with pytest.raises(PortError, match="attachment_conflicts"):
        _run(blob_database)
    assert not _rows(blob_database, "SELECT hash FROM core.blob")
    assert not _rows(blob_database, "SELECT step FROM port.step WHERE step = 7")


def test_attaching_a_blob_changes_the_record_hash_and_every_hash_still_verifies(
    blob_database: str,
) -> None:
    from precis.port.runner import Runner

    runner = Runner()
    for step in runner.steps:
        if step.step >= 7:
            break
        runner.run(blob_database, step=step.step)
    previous = _rows(blob_database, "SELECT hash FROM core.record WHERE id = 200")[0][
        "hash"
    ]
    runner.run(blob_database, step=7)
    assert (
        _rows(blob_database, "SELECT hash FROM core.record WHERE id = 200")[0]["hash"]
        != previous
    )
    assert not _rows(
        blob_database,
        "SELECT id FROM core.record WHERE hash <> core._record_hash(type, title, text, data, blob)",
    )


def test_a_wrong_declared_blob_hash_rolls_back_the_step(blob_database: str) -> None:
    from precis.port.runner import PortError, Runner

    with _connect(blob_database) as connection:
        connection.execute(
            "UPDATE chunk_blobs SET sha256 = repeat('f',64) WHERE chunk_id = 200"
        )
    with pytest.raises(PortError, match="source_blob_hashes_and_sizes"):
        _run(blob_database)
    assert not _rows(blob_database, "SELECT hash FROM core.blob")
    assert not _rows(blob_database, "SELECT step FROM port.step WHERE step = 7")
    assert all(
        s.finished is not None for s in Runner().status(blob_database) if s.step < 7
    )


def test_every_blob_check_passes_and_a_second_run_changes_nothing_including_old_rows(
    blob_database: str,
) -> None:
    from precis.port.runner import Runner

    before = _snapshot(blob_database)
    _run(blob_database)
    assert _snapshot(blob_database) == before
    for name, query in next(s for s in Runner().steps if s.step == 7).checks:
        assert _rows(blob_database, query) == [], name
    copied = _snapshot(blob_database, ("core", "port"))
    assert Runner().run(blob_database) == []
    assert _snapshot(blob_database, ("core", "port")) == copied


def test_pdfs_owned_only_by_excluded_things_are_cut_but_live_shared_and_unowned_pdfs_stay(
    blob_database: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with _connect(blob_database) as connection:
        connection.execute(
            "INSERT INTO pdfs(pdf_sha256,content_hash,page_count,size_bytes,storage_path) VALUES "
            "(repeat('c',64),repeat('d',64),1,10,'archive/retired.pdf'), "
            "(repeat('e',64),repeat('f',64),1,10,'archive/unowned.pdf')"
        )
        connection.execute(
            "UPDATE refs SET pdf_sha256 = repeat('c',64) WHERE ref_id = 1106"
        )
        connection.execute(
            "INSERT INTO refs(ref_id,kind,title,pdf_sha256,retired_at) "
            "VALUES (1500,'paper','Shared retired owner',repeat('a',64),'2026-02-01T00:00:00Z')"
        )
    _run(blob_database)
    assert _rows(
        blob_database,
        "SELECT reason FROM port.pdf_left_out WHERE pdf_sha256 = repeat('c',64)",
    ) == [{"reason": "retired"}]
    assert not _rows(
        blob_database, "SELECT hash FROM core.blob WHERE path = 'archive/retired.pdf'"
    )
    assert _rows(
        blob_database,
        "SELECT path FROM core.blob WHERE media = 'application/pdf' ORDER BY path",
    ) == [{"path": "archive/unowned.pdf"}, {"path": "corpus/paper.pdf"}]
    assert "07 left out blobs retired pdfs: 1" in capsys.readouterr().out
