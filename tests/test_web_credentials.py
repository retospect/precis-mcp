"""The primary Funnel login can carry an absolute temporary password expiry."""

from __future__ import annotations

import json
import multiprocessing
import os
import re
import stat
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

if sys.platform == "win32":
    pytest.skip(
        "The credential store requires POSIX file locks and directory descriptors.",
        allow_module_level=True,
    )

from precis.web.credentials import (
    Credential,
    CredentialError,
    CredentialFile,
    StaleCredential,
)


def _digest(char: str) -> str:
    return "scrypt$" + char * 32 + "$" + char * 128


_ORIGINAL = Credential("fixture-user", _digest("a"), "b" * 32)


def _normal(record: Credential) -> dict[str, str]:
    return {
        "username": record.username,
        "password_hash": record.password_hash,
        "revision": record.revision,
    }


@pytest.fixture
def path(tmp_path: Path) -> Path:
    source = tmp_path / "login.json"
    source.write_text(json.dumps(_normal(_ORIGINAL)), encoding="utf-8")
    source.chmod(0o600)
    return source


def test_temporary_password_returns_to_original_format_after_change(path: Path) -> None:
    store = CredentialFile(path)
    original = store.read()
    assert original.temporary_until is None
    temporary = store.replace(original, _digest("c"), temporary_until=2_000_000_000)
    assert temporary.temporary_until == 2_000_000_000
    assert temporary.revision != original.revision
    assert json.loads(path.read_text(encoding="utf-8")) == asdict(temporary)
    assert CredentialFile(path).read() == temporary
    with pytest.raises(StaleCredential):
        store.replace(replace(temporary, temporary_until=None), _digest("d"))
    permanent = store.replace(temporary, _digest("d"))
    assert permanent.temporary_until is None
    assert permanent.revision != temporary.revision
    assert store.read() == permanent
    assert json.loads(path.read_text(encoding="utf-8")) == _normal(permanent)


@pytest.mark.parametrize("expiry", [None, False, True, 0, -1, 1.5, "123"])
def test_invalid_temporary_expiry(path: Path, expiry: Any) -> None:
    store = CredentialFile(path)
    if expiry is not None:
        with pytest.raises(CredentialError):
            store.replace(_ORIGINAL, _digest("b"), temporary_until=expiry)
        assert store.read() == _ORIGINAL
    data = _normal(_ORIGINAL) | {"temporary_until": expiry}
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(CredentialError):
        store.read()


def test_rotate_persists_only_the_snapshot(path: Path) -> None:
    store = CredentialFile(path)
    original = store.read()
    assert original == _ORIGINAL
    with path.open("rb") as old:
        updated = store.replace(original, _digest("c"))
        assert json.load(old) == _normal(original)
        assert os.fstat(old.fileno()).st_ino != path.stat().st_ino
    assert updated.username == original.username
    assert updated.password_hash != original.password_hash
    assert updated.password_hash not in repr(updated)
    assert re.fullmatch("[0-9a-f]{32}", updated.revision)
    assert updated.revision != original.revision
    assert json.loads(path.read_text(encoding="utf-8")) == _normal(updated)
    assert CredentialFile(path).read() == updated
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert list(path.parent.iterdir()) == [path]
    again = store.replace(updated, original.password_hash)
    assert again.revision not in (original.revision, updated.revision)
    with pytest.raises(StaleCredential):
        store.replace(original, _digest("c"))
    assert store.read() == again


@pytest.mark.parametrize(
    "expected",
    [
        replace(_ORIGINAL, username="different"),
        replace(_ORIGINAL, password_hash=_digest("d")),
        replace(_ORIGINAL, revision="e" * 32),
    ],
)
def test_compare_every_field(path: Path, expected: Credential) -> None:
    store = CredentialFile(path)
    with pytest.raises(StaleCredential):
        store.replace(expected, _digest("c"))
    assert store.read() == _ORIGINAL


def test_only_one_process_can_rotate_the_same_revision(path: Path) -> None:
    store = CredentialFile(path)
    with ProcessPoolExecutor(
        max_workers=2, mp_context=multiprocessing.get_context("spawn")
    ) as workers:
        changes = [
            workers.submit(store.replace, _ORIGINAL, _digest(letter)) for letter in "cd"
        ]
        outcomes = [change.exception(timeout=30) for change in changes]
        assert sum(isinstance(exc, StaleCredential) for exc in outcomes) == 1
        assert outcomes.count(None) == 1
        assert store.read() == changes[outcomes.index(None)].result()


@pytest.mark.parametrize(
    "raw",
    [
        b"not-json",
        b"\xff",
        b"[]",
        b'{"username":"fixture-user"}',
        b'{"username":"other",' + json.dumps(_normal(_ORIGINAL)).encode()[1:],
        json.dumps(_normal(_ORIGINAL)).encode() + b" " * 4096,
    ],
)
def test_corrupt_or_oversized_input(path: Path, raw: bytes) -> None:
    path.write_bytes(raw)
    store = CredentialFile(path)
    with pytest.raises(CredentialError):
        store.read()
    with pytest.raises(CredentialError):
        store.replace(_ORIGINAL, _digest("d"))
    assert path.read_bytes() == raw


@pytest.mark.parametrize(
    "overrides",
    [
        {"password": "unexpected text"},
        {"username": ""},
        {"username": "bad\nname"},
        {"username": False},
        {"password_hash": _digest("A")},
        {"password_hash": _digest("c")[:-1]},
        {"password_hash": None},
        {"revision": "E" * 32},
        {"revision": "b" * 31},
        {"revision": 1},
    ],
)
def test_reject_invalid_fields(path: Path, overrides: dict[str, Any]) -> None:
    path.write_text(json.dumps(_normal(_ORIGINAL) | overrides), encoding="utf-8")
    with pytest.raises(CredentialError) as error:
        CredentialFile(path).read()
    assert _ORIGINAL.password_hash not in str(error.value)
    assert "unexpected text" not in str(error.value)


@pytest.mark.parametrize(
    "kind", ["missing", "symlink", "directory", "fifo", "group", "world", "owner"]
)
def test_unsafe_path_is_never_replaced(
    path: Path, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = path.with_suffix(".source")
    if kind in {"missing", "symlink", "directory", "fifo"}:
        path.rename(other)
        if kind == "symlink":
            path.symlink_to(other)
        elif kind == "directory":
            path.mkdir()
        elif kind == "fifo":
            os.mkfifo(path, 0o600)
    elif kind == "owner":
        other_uid = os.geteuid() + 1
        monkeypatch.setattr(os, "geteuid", lambda: other_uid)
    else:
        path.chmod(0o640 if kind == "group" else 0o604)
    store = CredentialFile(path)
    with pytest.raises(CredentialError):
        store.read()
    with pytest.raises(CredentialError):
        store.replace(_ORIGINAL, _digest("d"))
    if kind == "symlink":
        assert path.is_symlink() and CredentialFile(other).read() == _ORIGINAL
    elif kind == "missing":
        assert not path.exists()


@pytest.mark.parametrize(
    "value", ["not a password hash", _digest("A"), _digest("a") + "x"]
)
def test_invalid_replacement_never_reaches_disk(path: Path, value: str) -> None:
    store = CredentialFile(path)
    with pytest.raises(CredentialError) as error:
        store.replace(_ORIGINAL, value)
    assert value not in str(error.value)
    assert store.read() == _ORIGINAL
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("operation", ["fsync", "replace"])
def test_failed_rotation_keeps_original_and_cleans_up(
    path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        (temporary,) = set(path.parent.iterdir()) - {path}
        assert stat.S_IMODE(temporary.stat().st_mode) == 0o600
        raise OSError(_ORIGINAL.password_hash)

    with monkeypatch.context() as patch:
        patch.setattr(os, operation, fail)
        with pytest.raises(CredentialError) as error:
            CredentialFile(path).replace(_ORIGINAL, _digest("c"))
    assert _ORIGINAL.password_hash not in str(error.value)
    assert CredentialFile(path).read() == _ORIGINAL
    assert list(path.parent.iterdir()) == [path]


def test_create_is_private_and_never_overwrites_existing_entry(tmp_path: Path) -> None:
    target = tmp_path / "issued"
    file = CredentialFile(target)
    record = replace(_ORIGINAL, username="utilisateur-é")
    file.create(record)
    assert file.read() == record
    assert target.stat().st_mode & 0o777 == 0o600
    assert json.loads(target.read_text(encoding="utf-8")) == _normal(record)
    with pytest.raises(CredentialError):
        file.create(_ORIGINAL)
    alias = tmp_path / "alias"
    alias.symlink_to(target)
    with pytest.raises(CredentialError):
        CredentialFile(alias).create(_ORIGINAL)
    assert alias.is_symlink()
    assert file.read() == record


@pytest.mark.parametrize(
    "record",
    [
        replace(_ORIGINAL, username=" "),
        replace(_ORIGINAL, username="é" * 3000),
        replace(_ORIGINAL, revision="stale"),
        replace(_ORIGINAL, password_hash="unexpected text"),
    ],
)
def test_create_validates_before_publication(
    tmp_path: Path, record: Credential
) -> None:
    with pytest.raises(CredentialError) as error:
        CredentialFile(tmp_path / "issued").create(record)
    assert record.password_hash not in str(error.value)
    assert not list(tmp_path.iterdir())


def test_failed_create_removes_only_its_own_partial(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = path.with_suffix(".other")

    def fail(fd: int) -> None:
        assert stat.S_IMODE(os.fstat(fd).st_mode) == 0o600
        raise OSError("simulated failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail)
        with pytest.raises(CredentialError):
            CredentialFile(target).create(_ORIGINAL)
    assert not target.exists()
    assert CredentialFile(path).read() == _ORIGINAL
