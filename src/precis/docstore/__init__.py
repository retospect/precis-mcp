"""Named JSON and byte documents with revisions, independent of kind handlers.

MemoryStore and DirectoryStore carry the shared plugin document contract;
RecordStore represents each name as a core file and each revision as an
immutable blob. Nothing connects this package to the existing store yet.

DesignDocuments keeps a kind's description and document changes together.
For core records it reserves containers before writing, describes the result,
and moves files before retiring an identity replaced at the same slug. This
ordering avoids retirement cascading onto the new design's files. All core
writes stay in the caller's transaction; directory rollback covers ordinary
exceptions but cannot make a multi-file write survive process death atomically.
Retired designs need matching non-None identities to reuse their numbers, so
sharing a slug alone cannot attach an earlier design's annotations to a new one.

Plugin facts in RecordThings.data reserve the key ``_docstore`` for identity
metadata. Custom stores and keepers need a rollback-capable transaction()
context manager when used with DesignDocuments; the read/write protocol alone
cannot promise rollback after a description has failed.
"""

from typing import Any

from ._designs import DesignDocuments
from ._documents import (
    ANY,
    BadDocument,
    BadName,
    Delete,
    DirectoryStore,
    Document,
    DocumentMissing,
    DocumentStore,
    MemoryStore,
    Restore,
    RevisionConflict,
    Version,
    Write,
    canonical_json,
    check_name,
    is_json_name,
    readable_json,
    revision_of,
)
from ._record import RecordStore
from ._things import Described, MemoryThings, Namespace, RecordThings, Things

__all__ = [
    "ANY",
    "BadDocument",
    "BadName",
    "Delete",
    "Described",
    "DesignDocuments",
    "DirectoryStore",
    "Document",
    "DocumentMissing",
    "DocumentStore",
    "MemoryStore",
    "MemoryThings",
    "Namespace",
    "RecordStore",
    "RecordThings",
    "Restore",
    "RevisionConflict",
    "Things",
    "Version",
    "Write",
    "canonical_json",
    "check_name",
    "copy_documents",
    "is_json_name",
    "readable_json",
    "revision_of",
]


def copy_documents(
    src: DocumentStore, dst: DocumentStore, prefix: str = "", *, expect: Any
) -> list[str]:
    """Copy the current documents in one apply, leaving other destination names alone."""
    if expect is not None and expect is not ANY:
        raise ValueError("Pass expect=None for a first load or ANY to overwrite")
    names = src.names(prefix)
    documents = [src.read(name) for name in names]
    changes = [
        Write(doc.name, doc.json if is_json_name(doc.name) else doc.data, expect=expect)
        for doc in documents
    ]
    dst.apply(changes)
    return names
