"""Read the installed Oracle corpus and keep its entry index authoritative."""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import Mock

import mcp_dispatch
import pytest

from precis.data.oracle import TRADITIONS, OracleFiles
from precis.jobs.ingest_oracles import ingest_directory, read_sources
from precis.jobs.oracle_sync import compute_corpus_state, maybe_reingest
from precis.mcpd.gates import request_calls
from precis.mcpd.host import Host, build_dispatch
from precis.mcpd.kinds.oracle import Oracle
from precis.mcpd.static_host import register_static


def test_installed_traditions_keep_their_names_and_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source layout and the caller's working directory stay out of the digest."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "stoic.yaml").write_text("wrong file", encoding="utf-8")
    originals = {p: p.read_bytes() for p in sorted(TRADITIONS.glob("*.yaml"))}
    assert len(originals) == 12
    assert read_sources(TRADITIONS) == originals
    digest = hashlib.sha256()
    for path, data in originals.items():
        digest.update(path.name.encode() + b"\0" + data + b"\0")
    state = compute_corpus_state(TRADITIONS)
    assert state is not None and state.sha256 == digest.hexdigest()


def test_import_parses_the_bytes_that_were_hashed(tmp_path: Path) -> None:
    """An edit after capture cannot change the contents ingested under that digest."""
    path = tmp_path / "example.yml"
    path.write_text(
        "slug: example\ntitle: Example\nentries:\n  - body: First\n", encoding="utf-8"
    )
    captured = read_sources(tmp_path)
    path.write_text("invalid: [", encoding="utf-8")
    result = ingest_directory(captured, store=None, embedder=None, dry_run=True)
    assert result["files"] == result["chunks"] == 1


def test_source_reads_require_the_whole_oracle_grant() -> None:
    """Gate the inventory and full files as Oracle reads, including in batches."""
    registry = build_dispatch({"oracle": Oracle}).registry
    items = [
        {"path": "package-file/get"},
        {"path": "package-file/get", "id": "oracle/stoic.yaml"},
    ]
    expected = ("get", {"kind": "oracle"})
    assert request_calls(registry, "get", items[0]) == [expected]
    assert request_calls(registry, "get", {"calls": items}) == [expected, expected]


@pytest.mark.skipif(
    not hasattr(mcp_dispatch, "PackageFiles"), reason="legacy dispatcher"
)
def test_reader_lists_only_the_directory_and_returns_the_whole_file() -> None:
    """A read-only source has no second entry in generic semantic search."""
    host = Host(build_dispatch({"oracle": Oracle}))
    assert hasattr(host.registry, "files")
    files = host.registry.files
    names = tuple(sorted(f"oracle/{p.name}" for p in TRADITIONS.glob("*.yaml")))
    assert files.names() == names
    assert not files.snapshot("oracle")
    listing = host.execute("get", {"path": "package-file/get", "id": "oracle"})
    assert isinstance(listing, str)
    assert all(name in listing for name in names)
    call = {"path": "package-file/get", "id": "oracle/stoic.yaml"}
    assert host.execute("get", call) == (TRADITIONS / "stoic.yaml").read_text(
        encoding="utf-8"
    )
    with pytest.raises(mcp_dispatch.DispatchError):
        bound = host.registry.resolve("get", {**call, "id": "oracle/__init__.py"})
        assert isinstance(bound, mcp_dispatch.Bound)
        bound.run(None)


@pytest.mark.parametrize("disabled", ["oracle", "package-file"])
def test_operator_can_disable_raw_reads(
    monkeypatch: pytest.MonkeyPatch, disabled: str
) -> None:
    """The file action cannot bypass the operator's disabled list."""
    monkeypatch.setenv("PRECIS_KINDS_DISABLED", disabled)
    assert "package-file" not in build_dispatch({"oracle": Oracle}).registry.names()


def test_import_reads_only_registered_traditions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The importer reads the registry's bytes even when no such file exists on disk."""
    registry = Mock()
    registry.files.names.return_value = (
        "oracle/extra.yml",
        "oracle/nested/item.yaml",
        "oracle/readme.txt",
    )
    registry.files.read_bytes.return_value = b"slug: extra"
    monkeypatch.setattr(OracleFiles, "package_files", object(), raising=False)
    monkeypatch.setattr(mcp_dispatch, "Registry", lambda **kwargs: registry)
    assert read_sources(TRADITIONS) == {TRADITIONS / "extra.yml": b"slug: extra"}
    registry.register.assert_called_once_with("oracle", OracleFiles)
    registry.files.read_bytes.assert_called_once_with("oracle/extra.yml")

    registry.files.read_bytes.side_effect = FileNotFoundError("extra.yml")
    store = Mock()
    assert maybe_reingest(store, None)["status"] == "error"
    assert not store.mock_calls


def test_a_second_owner_cannot_use_the_oracle_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second source disables the whole-directory reader until it has its own gate."""
    registry = Mock(read_tool="get")
    reader = Mock()
    monkeypatch.setattr(mcp_dispatch, "package_file_plugin", reader, raising=False)
    registry.files.names.return_value = ("oracle/a.yaml", "private/b.yaml")
    register_static(registry)
    reader.assert_not_called()
    registry.files.names.return_value = ("oracle/a.yaml",)
    register_static(registry)
    reader.assert_called_once_with("get")
    registry.register.assert_called_with("package-file", reader.return_value)
