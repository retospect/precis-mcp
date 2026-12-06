# Copied from precis-pcb precis_pcb/docstore.py at ca1a0db.
r"""Named documents with revisions: what a pcb design is kept in.

A design is a handful of documents (:mod:`precis_pcb.design_files` says
which). This module is the interface they are read and written through, and
two implementations of it. It imports nothing of precis and nothing of the
rest of this package.

The interface, :class:`DocumentStore`:

- A document has a **name**: a relative POSIX path such as
  ``nano/board.json``. A segment starts with a lower-case letter or a
  digit, holds lower-case letters, digits, ``.``, ``_`` and ``-``, and does
  not end with a dot. No capitals: two names that differ only in case are
  one file in a directory of macOS or Windows. The name of one document is
  not a directory of another's (``a`` and ``a/b.json``): a write that
  would make it so is refused, in every store, so that any set of
  documents can be kept as files in a directory.
- A document is **JSON or bytes**, and the name says which: a name that ends
  in ``.json`` is a JSON document (any JSON value), every other name is
  bytes. A store keeps a JSON document as a value, not as text; how it is
  spelled at rest is the store's business.
- The revision is the lower-case hexadecimal SHA-256 of the bytes of a
  bytes document. For a ``.json`` name, hash the UTF-8 bytes of
  ``json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)``
  with no byte order mark or trailing newline. Object keys follow Python's
  lexicographic order of ``str`` by Unicode code point. Integers are decimal.
  Finite floats use Python's ``repr``, with the shortest significant digits
  that round-trip to the same double and Python's choice of notation, as in
  ``1.0``, ``0.1``, ``1e-07``, ``1e+16`` and ``-0.0``. The values ``1`` and
  ``1.0`` have different revisions. Booleans and null are ``true``, ``false``
  and ``null``. Strings are double quoted. Quotes, backslashes and U+0000
  through U+001F are escaped. Quotes and backslashes take a preceding
  backslash. Backspace, form feed, newline, carriage return and tab use
  ``\b``, ``\f``, ``\n``, ``\r`` and ``\t`` respectively. Other controls below
  U+0020 use ``\u`` followed by four lower-case hex digits. Every other
  character is literal. A string or a key with a surrogate code point is
  refused (:class:`BadDocument`): UTF-8 cannot carry it.
- ``read(name)`` gives the current content and revision together. With a
  revision it gives that state of the named document, or raises
  :class:`DocumentMissing` if the store does not hold it.
- ``versions(name)`` lists states newest first, with their revision, UTC
  time and author when known. A store with ``history`` keeps earlier states
  and records a removal with revision None. Equal consecutive revisions
  give one entry. A store without history lists only the current state.
  A name never written has an empty list in either store.
- Every write, delete and restore says what it **expects** to replace
  (``expect=``, a keyword without a default): a revision, ``None`` for
  "must not exist yet", or :data:`ANY`. When the document is in another
  state the change is refused with :class:`RevisionConflict` and nothing
  changes.
- :meth:`DocumentStore.apply` makes **several changes as one unit**: a
  list of :class:`Write`, :class:`Delete` and :class:`Restore`, each with its own
  expectation. Every name, every content and every expectation is checked
  before anything is changed, so a refused unit changes nothing. What
  happens when the process dies in the middle is the store's ``atomic``:
  True, and the unit is there whole or not at all; False, and the changes
  made up to then stay. On such a store the caller orders the changes so
  that each state on the way can be read.

Restoring a held revision writes its content again under the same name.
It can bring back a removed document with ``expect=None``. Restoring the
current revision checks the expectation and leaves the state as it is.

:class:`DirectoryStore` keeps files under a root directory. It reports
only the current revision, with the file's modification time and no author.
:class:`MemoryStore` keeps all states in memory; it is the working copy a change
is tried in before it is written, and the second implementation that keeps
the first from leaking file-system behaviour into the callers. A store over
records of a database (JSON in a json column, bytes in a blob, the record's
content hash as the revision) fits the same interface and is not written.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import KW_ONLY, dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Any, Final, Protocol, cast, runtime_checkable

__all__ = [
    "ANY",
    "BadDocument",
    "BadName",
    "Delete",
    "DirectoryStore",
    "Document",
    "DocumentMissing",
    "DocumentStore",
    "MemoryStore",
    "Restore",
    "RevisionConflict",
    "Version",
    "Write",
    "canonical_json",
    "check_name",
    "is_json_name",
    "readable_json",
    "revision_of",
]


class _Any:
    """``expect=ANY``: replace whatever is there."""

    def __repr__(self) -> str:
        return "ANY"


#: ``expect=ANY``: write without comparing revisions.
ANY: Final = _Any()


class BadName(ValueError):
    """The name is not a relative path of plain segments, or it says the
    wrong kind of document, or writing it would make one document's name
    a directory of another's."""


class BadDocument(ValueError):
    """The content is not what the name says: not a JSON value for a
    ``.json`` name (or one JSON cannot carry exactly), not bytes otherwise."""


class DocumentMissing(KeyError):
    """No document of that name at the requested state."""

    def __str__(self) -> str:
        return f"no document {self.args[0]!r}"


class RevisionConflict(RuntimeError):
    """The document is not at the revision the write expected."""

    def __init__(self, name: str, expected: str | None, found: str | None) -> None:
        self.name, self.expected, self.found = name, expected, found
        was = "absent" if found is None else f"at {found[:12]}"
        want = "absent" if expected is None else f"at {expected[:12]}"
        super().__init__(f"{name!r} is {was}; the write expected it {want}")


_SEGMENT = re.compile(r"[a-z0-9][a-z0-9._-]*\Z")


def check_name(name: str) -> str:
    """``name`` when it is a legal document name, else :class:`BadName`."""
    if not isinstance(name, str) or not name:
        raise BadName(f"a document name is a non-empty string, got {name!r}")
    for segment in name.split("/"):
        if not _SEGMENT.match(segment) or segment.endswith("."):
            raise BadName(
                f"{name!r}: each segment starts with a lower-case letter or a "
                "digit, holds lower-case letters, digits, '.', '_' and '-', does "
                "not end with a dot, and the path is relative"
            )
    return name


def is_json_name(name: str) -> bool:
    """A name that ends in ``.json`` names a JSON document."""
    return name.endswith(".json")


def _text(value: str, where: str) -> str:
    """``value``, refused when UTF-8 cannot carry it: a surrogate code
    point that stands alone."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise BadDocument(
            f"{where}: {value!r} holds a surrogate code point, which UTF-8 cannot carry"
        ) from None
    return value


def _plain(value: Any, where: str) -> Any:
    """``value`` as JSON carries it: tuples become lists, and what JSON would
    change silently (a key that is not a string, a float that is not finite,
    any other type) is refused."""
    if isinstance(value, str):
        return _text(value, where)
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise BadDocument(f"{where}: {value!r} is not a JSON number")
        return value
    if isinstance(value, (list, tuple)):
        return [_plain(v, f"{where}[{i}]") for i, v in enumerate(value)]
    if isinstance(value, dict):
        out = {}
        for key, v in value.items():
            if not isinstance(key, str):
                raise BadDocument(f"{where}: the key {key!r} is not a string")
            out[_text(key, where)] = _plain(v, f"{where}.{key}")
        return out
    raise BadDocument(f"{where}: {type(value).__name__} is not a JSON value")


def canonical_json(value: Any) -> str:
    """The one spelling of a JSON value that revisions are taken of: sorted
    keys, no spaces, non-ASCII characters as themselves. The same form as
    ``precis_geom.pcb.canonical_json``."""
    return json.dumps(
        _plain(value, "$"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


#: A list or an object is written on one line when it fits in this many
#: characters, indentation included.
_LINE = 100


def _one_line(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(", ", ": "),
        ensure_ascii=False,
        allow_nan=False,
    )


def _readable(value: Any, depth: int, out: list[str]) -> None:
    text = _one_line(value)
    if not isinstance(value, (dict, list)) or depth + len(text) <= _LINE:
        out.append(text)
        return
    pad = " " * (depth + 1)
    if isinstance(value, dict):
        out.append("{\n")
        keys = sorted(value)
        for i, key in enumerate(keys):
            out.append(f"{pad}{_one_line(key)}: ")
            _readable(value[key], depth + 1, out)
            out.append(",\n" if i < len(keys) - 1 else "\n")
        out.append(" " * depth + "}")
    else:
        out.append("[\n")
        for i, item in enumerate(value):
            out.append(pad)
            _readable(item, depth + 1, out)
            out.append(",\n" if i < len(value) - 1 else "\n")
        out.append(" " * depth + "]")


def readable_json(value: Any) -> str:
    """A JSON value as text a person can read and a diff can show: sorted
    keys, one member per line, and a list or an object on one line when it
    fits there. Ends with a newline. The same value always gives the same
    text."""
    out: list[str] = []
    _readable(_plain(value, "$"), 0, out)
    out.append("\n")
    return "".join(out)


def revision_of(content: Any) -> str:
    """The revision of a document's content: the SHA-256 of the bytes, or of
    the canonical JSON of the value. Whitespace and key order of a JSON
    document at rest do not change it."""
    if isinstance(content, (bytes, bytearray, memoryview)):
        data = bytes(content)
    else:
        data = canonical_json(content).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Document:
    """One document as read: its content and the revision of that state.

    The name says where the content is (:func:`is_json_name`): ``json`` for
    a JSON document, ``data`` for bytes; the other is None. A JSON document
    whose value is null has ``json=None`` too, so ask the name, not the
    field."""

    name: str
    revision: str
    json: Any = None
    data: bytes | None = None


@dataclass(frozen=True)
class Version:
    """One state of a name, with its UTC time and author when known."""

    revision: str | None
    at: datetime | None
    by: str | None


@dataclass(frozen=True)
class Write:
    """A change for :meth:`DocumentStore.apply`: replace the document
    ``name`` whole with ``content``, a JSON value for a ``.json`` name and
    bytes for any other."""

    name: str
    content: Any
    _: KW_ONLY
    expect: Any


@dataclass(frozen=True)
class Delete:
    """A change for :meth:`DocumentStore.apply`: remove the document
    ``name``."""

    name: str
    _: KW_ONLY
    expect: Any


@dataclass(frozen=True)
class Restore:
    """Make a revision held for this name current again."""

    name: str
    revision: str
    _: KW_ONLY
    expect: Any


@runtime_checkable
class DocumentStore(Protocol):
    r"""Named documents with revisions.

    The revision is the lower-case hexadecimal SHA-256 of the bytes of a
    bytes document. For a ``.json`` name, hash the UTF-8 bytes of
    ``json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)``
    with no byte order mark or trailing newline. Object keys follow Python's
    lexicographic order of ``str`` by Unicode code point. Integers are decimal.
    Finite floats use Python's ``repr``, with the shortest significant digits
    that round-trip to the same double and Python's choice of notation, as in
    ``1.0``, ``0.1``, ``1e-07``, ``1e+16`` and ``-0.0``. The values ``1`` and
    ``1.0`` have different revisions. Booleans and null are ``true``, ``false``
    and ``null``. Strings are double quoted. Quotes, backslashes and U+0000
    through U+001F are escaped. Quotes and backslashes take a preceding
    backslash. Backspace, form feed, newline, carriage return and tab use
    ``\b``, ``\f``, ``\n``, ``\r`` and ``\t`` respectively. Other controls below
    U+0020 use ``\u`` followed by four lower-case hex digits. Every other
    character is literal. A string or a key with a surrogate code point is
    refused (:class:`BadDocument`): UTF-8 cannot carry it.
    """

    #: Whether :meth:`apply` survives the death of the process whole or not
    #: at all. False: the changes made up to then stay.
    atomic: bool

    #: Whether earlier states, including removals, are kept.
    history: bool

    def names(self, prefix: str = "") -> list[str]:
        """The names that start with ``prefix``, sorted."""
        ...

    def revision(self, name: str) -> str | None:
        """The document's revision, or None when there is none."""
        ...

    def versions(self, name: str) -> list[Version]:
        """States newest first, including removals when history is kept.
        An unknown name has no states. An invalid name raises :class:`BadName`."""
        ...

    def read(self, name: str, revision: str | None = None) -> Document:
        """The current or specified state, or :class:`DocumentMissing`."""
        ...

    def read_json(self, name: str) -> Any:
        """The value of a JSON document. :class:`DocumentMissing`."""
        ...

    def read_bytes(self, name: str) -> bytes:
        """The content of a bytes document. :class:`DocumentMissing`."""
        ...

    def write_json(self, name: str, value: Any, *, expect: Any) -> str:
        """Replace a JSON document whole; returns the new revision."""
        ...

    def write_bytes(self, name: str, data: bytes, *, expect: Any) -> str:
        """Replace a bytes document whole; returns the new revision."""
        ...

    def delete(self, name: str, *, expect: Any) -> None:
        """Remove a document. :class:`DocumentMissing` when there is none."""
        ...

    def restore(self, name: str, revision: str, *, expect: Any) -> str:
        """Make a held state current, or raise :class:`DocumentMissing`."""
        ...

    def apply(
        self, changes: Iterable[Write | Delete | Restore]
    ) -> dict[str, str | None]:
        """Make the changes as one unit, in the order given. Returns the
        new revision by name, None for a document that was removed.

        Before anything is changed every change is checked: its name
        (:class:`BadName`), its content (:class:`BadDocument`), that no
        two changes name one document (``ValueError``), that a document to
        remove or a revision to restore is there (:class:`DocumentMissing`),
        and that each document is in the state its change expects
        (:class:`RevisionConflict`).

        A written or restored name must not be a directory of another document's name
        and must not lie under one (:class:`BadName`). It is compared with
        the documents that are there before the unit, also with one the
        unit removes, and with the other names the unit writes: to put
        ``a/b.json`` where ``a`` was takes two units."""
        ...


def _json_name(name: str) -> str:
    check_name(name)
    if not is_json_name(name):
        raise BadName(f"{name!r} is not a JSON document: its name must end in .json")
    return name


def _bytes_name(name: str) -> str:
    check_name(name)
    if is_json_name(name):
        raise BadName(f"{name!r} is a JSON document: write a value, not bytes")
    return name


def _bytes(name: str, data: Any) -> bytes:
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise BadDocument(f"{name!r}: bytes expected, got {type(data).__name__}")
    return bytes(data)


#: The content of a step that removes its document.
_REMOVE: Final = object()


def _above(name: str) -> Iterator[str]:
    """The names ``name`` lies under: ``a`` and ``a/b`` of ``a/b/c.json``."""
    at = name.find("/")
    while at != -1:
        yield name[:at]
        at = name.find("/", at + 1)


def _directory_of(above: str, below: str) -> BadName:
    return BadName(
        f"{above!r} would be a directory of {below!r}: the name of one "
        "document is not a directory of another's"
    )


def _steps(changes: Iterable[Write | Delete | Restore]) -> list[tuple[str, Any, Any]]:
    """The changes as (name, expect, content), each checked as far as it
    can be without the store. The content is the plain JSON value, the
    bytes, the Restore to resolve, or :data:`_REMOVE`."""
    steps: list[tuple[str, Any, Any]] = []
    named: set[str] = set()
    for change in changes:
        if isinstance(change, Write):
            name = check_name(change.name)
            if is_json_name(name):
                content = _plain(change.content, "$")
            else:
                content = _bytes(name, change.content)
        elif isinstance(change, Restore):
            name, content = check_name(change.name), change
        elif isinstance(change, Delete):
            name, content = check_name(change.name), _REMOVE
        else:
            raise TypeError(
                f"a change is a Write, Delete or Restore, got {type(change).__name__}"
            )
        expect = change.expect
        if expect is not ANY and expect is not None and not isinstance(expect, str):
            raise TypeError("expect= is a revision, None (must not exist) or ANY")
        if name in named:
            raise ValueError(f"two changes of one unit name {name!r}")
        named.add(name)
        steps.append((name, expect, content))
    written = {name for name, _, content in steps if content is not _REMOVE}
    for name, _, content in steps:
        if content is _REMOVE:
            continue
        for above in _above(name):
            if above in written:
                raise _directory_of(above, name)
    return steps


def _expected(name: str, expect: Any, content: Any, found: str | None) -> None:
    if content is _REMOVE and found is None:
        raise DocumentMissing(name)
    if expect is not ANY and expect != found:
        raise RevisionConflict(name, expect, found)


class MemoryStore:
    """All states of each name, for the lifetime of the store.

    Each changing unit takes one time from ``clock`` (by default, now in
    UTC) and records ``by`` as its author. A naive clock reads as UTC.
    If the clock goes back, the unit uses the latest time of the names
    it changes.
    """

    atomic = True
    history = True

    def __init__(
        self, by: str | None = None, clock: Callable[[], datetime] | None = None
    ) -> None:
        self._by = by
        self._clock = clock if clock is not None else lambda: datetime.now(UTC)
        self._lock = RLock()
        self._docs: dict[str, str] = {}
        self._content: dict[tuple[str, str], bytes] = {}
        self._versions: dict[str, list[Version]] = {}

    def names(self, prefix: str = "") -> list[str]:
        with self._lock:
            return sorted(n for n in self._docs if n.startswith(prefix))

    def revision(self, name: str) -> str | None:
        with self._lock:
            return self._docs.get(check_name(name))

    def versions(self, name: str) -> list[Version]:
        with self._lock:
            return list(reversed(self._versions.get(check_name(name), [])))

    def read(self, name: str, revision: str | None = None) -> Document:
        check_name(name)
        with self._lock:
            if revision is None:
                revision = self._docs.get(name)
            if revision is None or (name, revision) not in self._content:
                raise DocumentMissing(name)
            content = self._content[name, revision]
        if is_json_name(name):
            # a fresh copy: the caller may change what it was given
            return Document(name, revision, json=json.loads(content))
        return Document(name, revision, data=content)

    def read_json(self, name: str) -> Any:
        return self.read(_json_name(name)).json

    def read_bytes(self, name: str) -> bytes:
        return cast(bytes, self.read(_bytes_name(name)).data)

    def write_json(self, name: str, value: Any, *, expect: Any) -> str:
        made = self.apply([Write(_json_name(name), value, expect=expect)])
        return cast(str, made[name])

    def write_bytes(self, name: str, data: bytes, *, expect: Any) -> str:
        made = self.apply([Write(_bytes_name(name), data, expect=expect)])
        return cast(str, made[name])

    def restore(self, name: str, revision: str, *, expect: Any) -> str:
        self.apply([Restore(name, revision, expect=expect)])
        return revision

    def delete(self, name: str, *, expect: Any) -> None:
        self.apply([Delete(name, expect=expect)])

    def _clear(self, steps: list[tuple[str, Any, Any]]) -> None:
        """No written name is a directory of a document that is there, and
        none lies under one. A dict would hold both; a directory cannot."""
        # a name that is a document already makes no new directory
        new = [
            name
            for name, _, content in steps
            if content is not _REMOVE and name not in self._docs
        ]
        if not new:
            return
        under: dict[str, str] = {}
        for there in sorted(self._docs):
            for above in _above(there):
                under.setdefault(above, there)
        for name in new:
            if name in under:
                raise _directory_of(name, under[name])
            for above in _above(name):
                if above in self._docs:
                    raise _directory_of(above, name)

    def apply(
        self, changes: Iterable[Write | Delete | Restore]
    ) -> dict[str, str | None]:
        steps = _steps(changes)
        with self._lock:
            self._clear(steps)
            made: dict[str, str | None] = {}
            payloads: dict[tuple[str, str], bytes] = {}
            for name, expect, content in steps:
                found = self.revision(name)
                if isinstance(content, Restore):
                    if (name, content.revision) not in self._content:
                        raise DocumentMissing(name)
                    made[name] = content.revision
                elif content is _REMOVE:
                    made[name] = None
                else:
                    data = (
                        canonical_json(content).encode("utf-8")
                        if is_json_name(name)
                        else content
                    )
                    digest = revision_of(data)
                    made[name] = digest
                    payloads[name, digest] = data
                _expected(name, expect, content, found)

            changed = [name for name in made if made[name] != self._docs.get(name)]
            if changed:
                at = self._clock()
                at = (
                    at.replace(tzinfo=UTC)
                    if at.utcoffset() is None
                    else at.astimezone(UTC)
                )
                # Keep the whole unit together even if the clock stepped back.
                for name in changed:
                    if name in self._versions:
                        previous = self._versions[name][-1].at
                        if previous is not None:
                            at = max(at, previous)
                self._content.update(payloads)
                for name in changed:
                    revision = made[name]
                    if revision is None:
                        del self._docs[name]
                    else:
                        self._docs[name] = revision
                    self._versions.setdefault(name, []).append(
                        Version(revision, at, self._by)
                    )
            return made


class DirectoryStore:
    """The documents as files under ``root``, one file per document, the
    name as the path below it.

    A JSON document is written as :func:`readable_json`, so that a diff
    shows what changed; its revision is taken of the value, so editing the
    file by hand without changing the value changes nothing. A write goes to
    a temporary file beside the target and is renamed over it: a reader
    sees the old document or the new one, never half of one. A file whose
    path is not a legal name is not a document and is not listed: one that
    starts with a dot (the temporary files, what a version-control tool
    keeps there), one with a capital (a person's ``README.md``). A name
    that a symbolic link would lead out of the root is refused, and such a
    file is not listed; a link that leads to no file is not listed either.

    A name that is a directory under the root cannot be written, whatever
    the directory holds, and a name under a file cannot either
    (:class:`BadName`, before anything is changed).

    The expectations of a unit are compared and its files replaced under
    an exclusive lock on the root directory, so two writers through this
    class do not both win. Where the platform has no ``fcntl`` the
    comparison still happens, without the lock. An editor or a
    ``git checkout`` takes no lock: a caller that must not lose such a
    change passes the revision it read.

    A unit is not atomic here: its files are replaced one after the other,
    in the order given, and a process that dies in between leaves the
    first of them replaced.
    """

    atomic = False
    history = False

    def __init__(self, root: str | os.PathLike[str], *, create: bool = False) -> None:
        self.root = Path(root)
        if create:
            self.root.mkdir(parents=True, exist_ok=True)
        if not self.root.exists():
            raise FileNotFoundError(f"no directory {str(self.root)!r}")
        if not self.root.is_dir():
            raise NotADirectoryError(f"{str(self.root)!r} is not a directory")
        self._real = self.root.resolve()

    def __repr__(self) -> str:
        return f"DirectoryStore({str(self.root)!r})"

    def _path(self, name: str) -> Path:
        path = self.root.joinpath(*check_name(name).split("/"))
        if not self._inside(path):
            raise BadName(f"{name!r} leads out of the root through a symbolic link")
        return path

    def _inside(self, path: Path) -> bool:
        return path.resolve().is_relative_to(self._real)

    def names(self, prefix: str = "") -> list[str]:
        found = []
        for base, dirs, files in os.walk(self.root):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            below = Path(base).relative_to(self.root).as_posix()
            for file in files:
                name = file if below == "." else f"{below}/{file}"
                if not name.startswith(prefix) or not _legal(name):
                    continue
                path = Path(base, file)
                # a link that leads out of the root, or to no file, is no
                # document: `read` would not give it
                if path.is_symlink() and not (self._inside(path) and path.is_file()):
                    continue
                found.append(name)
        return sorted(found)

    def revision(self, name: str) -> str | None:
        try:
            return self.read(name).revision
        except DocumentMissing:
            return None

    @staticmethod
    def _document(name: str, data: bytes) -> Document:
        if is_json_name(name):
            value = _parse(name, data)
            return Document(name, revision_of(value), json=value)
        return Document(name, revision_of(data), data=data)

    def versions(self, name: str) -> list[Version]:
        try:
            with self._path(name).open("rb") as file:
                document = self._document(name, file.read())
                at = datetime.fromtimestamp(os.fstat(file.fileno()).st_mtime, UTC)
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
            return []
        return [Version(document.revision, at, None)]

    def read(self, name: str, revision: str | None = None) -> Document:
        try:
            data = self._path(name).read_bytes()
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
            raise DocumentMissing(name) from None
        document = self._document(name, data)
        if revision is not None and revision != document.revision:
            raise DocumentMissing(name)
        return document

    def read_json(self, name: str) -> Any:
        return self.read(_json_name(name)).json

    def read_bytes(self, name: str) -> bytes:
        return cast(bytes, self.read(_bytes_name(name)).data)

    def write_json(self, name: str, value: Any, *, expect: Any) -> str:
        made = self.apply([Write(_json_name(name), value, expect=expect)])
        return cast(str, made[name])

    def write_bytes(self, name: str, data: bytes, *, expect: Any) -> str:
        made = self.apply([Write(_bytes_name(name), data, expect=expect)])
        return cast(str, made[name])

    def restore(self, name: str, revision: str, *, expect: Any) -> str:
        self.apply([Restore(name, revision, expect=expect)])
        return revision

    def delete(self, name: str, *, expect: Any) -> None:
        self.apply([Delete(name, expect=expect)])

    def apply(
        self, changes: Iterable[Write | Delete | Restore]
    ) -> dict[str, str | None]:
        steps = _steps(changes)
        paths = {name: self._path(name) for name, _, _ in steps}
        made: dict[str, str | None] = {}
        with self._locked():
            self._clear(steps, paths)
            writes: dict[str, bytes] = {}
            for name, expect, content in steps:
                found = self.revision(name)
                if isinstance(content, Restore):
                    if found is None or content.revision != found:
                        raise DocumentMissing(name)
                    made[name] = found
                elif content is _REMOVE:
                    made[name] = None
                else:
                    made[name] = revision_of(content)
                    writes[name] = (
                        readable_json(content).encode("utf-8")
                        if is_json_name(name)
                        else content
                    )
                _expected(name, expect, content, found)
            for name, revision in made.items():
                if revision is None:
                    self._remove(paths[name])
                elif name in writes:
                    self._replace(paths[name], writes[name])
        return made

    def _clear(self, steps: list[tuple[str, Any, Any]], paths: dict[str, Path]) -> None:
        """No written name is a directory there, and none lies under a
        file: the operating system would refuse the write, and inside a
        unit only after the changes before it were made."""
        for name, _, content in steps:
            if content is _REMOVE:
                continue
            if paths[name].is_dir():
                raise BadName(
                    f"{name!r} is a directory there: the name of one document "
                    "is not a directory of another's"
                )
            for above in _above(name):
                path = self.root.joinpath(*above.split("/"))
                if os.path.lexists(path) and not path.is_dir():
                    raise _directory_of(above, name)

    def _remove(self, path: Path) -> None:
        path.unlink()
        # leave no empty directory behind: a directory is not a document
        for parent in path.relative_to(self.root).parents:
            if str(parent) == ".":
                break
            with contextlib.suppress(OSError):
                (self.root / parent).rmdir()

    @staticmethod
    def _replace(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(
            dir=path.parent, prefix=".tmp-", suffix="-" + path.name
        )
        try:
            with os.fdopen(handle, "wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        try:
            import fcntl
        except ImportError:  # no fcntl on this platform: compare without a lock
            yield
            return
        lock = os.open(self.root, os.O_RDONLY)
        try:
            # Bounded: a writer that died holding the directory must not
            # hang every later one (this differs from the plugin's copy).
            give_up = time.monotonic() + _LOCK_WAIT
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= give_up:
                        raise TimeoutError(
                            f"{self.root}: another writer has held the directory "
                            f"for {_LOCK_WAIT:g} s; end that writer and retry"
                        ) from None
                    time.sleep(0.02)
            yield
        finally:
            os.close(lock)  # closing it releases the lock


#: Seconds a directory writer waits for another one before it gives up.
_LOCK_WAIT = 30.0


def _legal(name: str) -> bool:
    try:
        check_name(name)
    except BadName:
        return False
    return True


def _parse(name: str, data: bytes) -> Any:
    try:
        return json.loads(data.decode("utf-8"), parse_constant=_refuse_constant)
    except (UnicodeDecodeError, ValueError) as exc:
        raise BadDocument(f"{name!r} is not JSON: {exc}") from None


def _refuse_constant(text: str) -> Any:
    raise ValueError(f"{text} is not a JSON number")
