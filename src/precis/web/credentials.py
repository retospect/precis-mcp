"""Owner-private primary login for the HTTPS Funnel.

Lock the containing directory so independent workers compare against the
same current revision even after a replacement changes the file's inode.
All operations use the locked directory descriptor.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path

_LIMIT = 4096
_HASH = re.compile(r"scrypt\$[0-9a-f]{32}\$[0-9a-f]{128}")
_REVISION = re.compile(r"[0-9a-f]{32}")


class CredentialError(RuntimeError):
    """The configured credential cannot be read or changed safely."""


class StaleCredential(CredentialError):
    """The credential changed after the caller authenticated."""


@dataclass(frozen=True, slots=True)
class Credential:
    username: str
    password_hash: str = field(repr=False)
    revision: str = field(repr=False)
    temporary_until: int | None = None


def _unique(items: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(items)
    if len(result) != len(items):
        raise CredentialError("Duplicate credential field.")
    return result


def _validate(data: object) -> Credential:
    required = {"username", "password_hash", "revision"}
    if (
        not isinstance(data, dict)
        or data.keys() not in (required, required | {"temporary_until"})
        or not all(isinstance(data[key], str) for key in required)
        or not data["username"].isprintable()
        or not data["username"].strip()
        or data["username"] != data["username"].strip()
        or not _HASH.fullmatch(data["password_hash"])
        or not _REVISION.fullmatch(data["revision"])
    ):
        raise CredentialError("Invalid credential file.")
    if "temporary_until" in data:
        until = data["temporary_until"]
        if type(until) is not int or until <= 0:
            raise CredentialError("Invalid temporary password expiry.")
    return Credential(**data)


class CredentialFile:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _locked(self, mode: int) -> Iterator[int]:
        try:
            directory = os.open(
                self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            )
            try:
                info = os.fstat(directory)
                if info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022:
                    raise CredentialError("Unsafe credential directory.")
                fcntl.flock(directory, mode)
                yield directory
            finally:
                os.close(directory)
        except (OSError, ValueError, RecursionError):
            raise CredentialError("Cannot access the credential file.") from None

    def _read(self, directory: int) -> Credential:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
        fd = os.open(self.path.name, flags, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
                or not 0 < info.st_size <= _LIMIT
            ):
                raise CredentialError("Invalid or unsafe credential file.")
            raw = os.read(fd, _LIMIT + 1)
            if len(raw) != info.st_size:
                raise CredentialError("Incomplete credential file.")
        finally:
            os.close(fd)
        return _validate(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique))

    def read(self) -> Credential:
        """Read a fresh snapshot, failing closed on a malformed or unsafe file."""
        with self._locked(fcntl.LOCK_SH) as directory:
            return self._read(directory)

    def _write(self, directory: int, record: Credential, *, rotate: bool) -> None:
        if type(record) is not Credential:
            raise CredentialError("Invalid credential.")
        data = asdict(record)
        if record.temporary_until is None:
            del data["temporary_until"]
        _validate(data)
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        if len(raw) > _LIMIT:
            raise CredentialError("Credential too large.")

        # A first write reserves its own name. Only a rotation replaces an
        # existing file, keeping the previous snapshot until publication.
        name = f".credential-{secrets.token_hex(12)}" if rotate else self.path.name
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(name, flags, 0o600, dir_fd=directory)
        complete = False
        try:
            try:
                os.fchmod(fd, 0o600)
                if os.write(fd, raw) != len(raw):
                    raise CredentialError("Incomplete credential write.")
                os.fsync(fd)
            finally:
                os.close(fd)
            if rotate:
                os.replace(
                    name, self.path.name, src_dir_fd=directory, dst_dir_fd=directory
                )
            complete = True
        finally:
            if not complete:
                with suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=directory)

    def create(self, record: Credential) -> None:
        """Provision a login exactly once at a vacant path."""
        with self._locked(fcntl.LOCK_EX) as directory:
            self._write(directory, record, rotate=False)

    def replace(
        self, expected: Credential, new_hash: str, *, temporary_until: int | None = None
    ) -> Credential:
        """Rotate this snapshot, clearing any previous expiry by default."""
        with self._locked(fcntl.LOCK_EX) as directory:
            current = self._read(directory)
            if type(expected) is not Credential or current != expected:
                raise StaleCredential("The credential has changed.")
            updated = Credential(
                current.username, new_hash, secrets.token_hex(16), temporary_until
            )
            self._write(directory, updated, rotate=True)
            return updated
