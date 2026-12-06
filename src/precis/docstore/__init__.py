"""Named JSON and byte documents with revisions, independent of kind handlers.

mcp_dispatch_store supplies the shared contract, memory and directory stores.
RecordStore represents each name as a core file and each revision as an
immutable blob. Nothing connects this package to the existing store yet.

DesignDocuments keeps a kind's description and document changes together.
For core records it reserves containers before writing, describes the result,
and moves files before retiring an identity replaced at the same slug. This
ordering avoids retirement cascading onto the new design's files. All core
writes stay in the caller's transaction.
Retired designs need matching non-None identities to reuse their numbers, so
sharing a slug alone cannot attach an earlier design's annotations to a new one.

Plugin facts in RecordThings.data reserve the key ``_docstore`` for identity
metadata. DesignDocuments requires RecordStore and RecordThings on the same
connection so design numbers and documents share a database rollback boundary.
"""

from ._designs import DesignDocuments
from ._record import RecordStore
from ._things import Described, Namespace, RecordThings

__all__ = [
    "Described",
    "DesignDocuments",
    "Namespace",
    "RecordStore",
    "RecordThings",
]
